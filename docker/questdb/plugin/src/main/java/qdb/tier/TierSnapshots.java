package qdb.tier;

import qdb.util.Json;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableToken;
import io.questdb.std.ObjHashSet;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Consumer;
import java.util.function.Supplier;

/**
 * Whole-node state kept in the bucket: bootstrap snapshots ({@code _qdb/snapshots}, taken by
 * {@link #snapshot}, unpacked by {@link #restoreIfEmpty} before QuestDB opens an empty database) and
 * the cluster-wide storage policies ({@code _qdb/policies.json}, {@link #syncPolicies}).
 */
final class TierSnapshots {
    private final TierConfig cfg;
    private final CairoEngine engine;
    private final S3 s3;
    private final Path dbRoot;
    private final Path root;
    private final Path stateDir;
    private final StateFiles state;
    private final Supplier<Sql> sql;
    private final Refs localRefs;
    private final EventSink events;

    TierSnapshots(TierConfig cfg, CairoEngine engine, S3 s3, Path dbRoot, Path stateDir, StateFiles state,
                  Supplier<Sql> sql, Refs localRefs, EventSink events) {
        this.cfg = cfg;
        this.engine = engine;
        this.s3 = s3;
        this.dbRoot = dbRoot;
        this.root = dbRoot.getParent();
        this.stateDir = stateDir;
        this.state = state;
        this.sql = sql;
        this.localRefs = localRefs;
        this.events = events;
    }

    // ===================================================================== snapshots

    /** the objects this node reads; throws instead of returning a partial list */
    interface Refs {
        Set<String> get() throws IOException;
    }

    String snapshot() throws Exception {
        Path tar = stateDir.resolve("snapshot-" + TierAgent.nowMillis() + ".tar");
        Path ckpt = Path.of(engine.getConfiguration().getCheckpointRoot().toString()).toAbsolutePath();
        sql.get().exec("CHECKPOINT CREATE");
        final Set<String> refs;
        try {
            refs = localRefs.get(); // as of the checkpoint: what the snapshot's symlinks point at; an error fails the snapshot
            run(List.of("tar", "--sparse", "-C", root.toString(), "-cf", tar.toString(),
                    dbRoot.getFileName().toString(), root.relativize(ckpt).toString()));
        } finally {
            sql.get().exec("CHECKPOINT RELEASE");
        }
        try {
            String sha = S3.sha256Hex(tar);
            long size = Files.size(tar);
            String key = "_qdb/snapshots/" + Partitions.iso(TierAgent.nowMicros()).replace(":", "") + "-" + cfg.node + ".tar";
            s3.putFile(cfg.prefix + key, tar, sha);
            Map<String, Object> l = new LinkedHashMap<>();
            l.put("key", key);
            l.put("sha256", sha);
            l.put("size", size);
            l.put("node", cfg.node);
            l.put("at", Partitions.iso(TierAgent.nowMicros()));
            l.put("atMillis", TierAgent.nowMillis());
            l.put("refs", new ArrayList<>(refs));
            s3.put(cfg.prefix + "_qdb/snapshots/latest.json", Json.write(l).getBytes(StandardCharsets.UTF_8), "application/json", null, false);
            events.event(null, null, "snapshot", key + " bytes=" + size);
            return key + " (" + size + " bytes)";
        } finally {
            Files.deleteIfExists(tar);
        }
    }

    /**
     * Before QuestDB opens an empty database: unpack the newest snapshot into the root and ask
     * QuestDB to recover it from the checkpoint ({@code _restore}). Remote partitions are symlinks in
     * the snapshot, so it holds only the hot data.
     */
    static void restoreIfEmpty(TierConfig cfg, Path dbRoot) throws Exception {
        Path root = dbRoot.toAbsolutePath().getParent();
        if (Files.isDirectory(dbRoot)) {
            try (DirectoryStream<Path> ds = Files.newDirectoryStream(dbRoot, "tables.d.*")) {
                if (ds.iterator().hasNext()) {
                    return; // not empty
                }
            }
        }
        S3 s3 = cfg.s3();
        S3.Response latest = s3.get(cfg.prefix + "_qdb/snapshots/latest.json");
        if (latest == null) {
            System.err.println("tier: bootstrap requested but the bucket has no snapshot; starting empty");
            return;
        }
        Map<String, Object> l = Json.obj(latest.text());
        String key = Json.str(l.get("key"), "");
        Path state = root.resolve(".tier");
        Files.createDirectories(state);
        Path tar = state.resolve("bootstrap.tar");
        System.err.println("tier: bootstrapping from " + key);
        s3.getFile(cfg.prefix + key, tar);
        String sha = S3.sha256Hex(tar);
        if (!sha.equals(Json.str(l.get("sha256"), sha))) {
            throw new IOException("snapshot checksum mismatch: " + key);
        }
        if (Files.isDirectory(dbRoot)) {
            Partitions.deleteTree(dbRoot); // empty but for scaffolding
        }
        if (l.get("refs") instanceof List<?> refs) {
            for (Object o : refs) {
                if (s3.head(cfg.prefix + o) < 0) {
                    throw new IOException("snapshot " + key + " points at " + o + ", which is gone from the bucket; take a new tier_snapshot()");
                }
            }
        }
        run(List.of("tar", "-C", root.toString(), "-xf", tar.toString()));
        Files.deleteIfExists(tar);
        Files.writeString(root.resolve("_restore"), "");
        System.err.println("tier: snapshot unpacked; QuestDB will recover it from the checkpoint");
    }

    private static void run(List<String> cmd) throws IOException, InterruptedException {
        Process p = new ProcessBuilder(cmd).redirectErrorStream(true).start();
        String out = new String(p.getInputStream().readAllBytes(), StandardCharsets.UTF_8);
        if (p.waitFor() != 0) {
            throw new IOException(String.join(" ", cmd) + ": " + out.trim());
        }
    }

    // ===================================================================== policies

    /**
     * Keep every node's {@code _storage_policy} files and the bucket's registry in step: a policy
     * changed on a node (ALTER TABLE ... SET / DROP STORAGE POLICY) is published; one changed
     * elsewhere is written here. The policy is then the same cluster-wide, like Enterprise's
     * replicated table metadata, and survives a leader change.
     */
    @SuppressWarnings("unchecked")
    void syncPolicies(ObjHashSet<TableToken> tokens) throws IOException {
        String key = cfg.prefix + "_qdb/policies.json";
        S3.Response r = s3.get(key);
        Map<String, Object> remote = r == null ? new LinkedHashMap<>() : Json.obj(r.text());
        Map<String, Object> synced = state.read("policy-sync.json");
        Map<String, Object> publish = new LinkedHashMap<>();
        long now = TierAgent.nowMillis();
        for (int i = 0, n = tokens.size(); i < n; i++) {
            TableToken tok = tokens.get(i);
            String name = tok.getTableName();
            if (!TierAgent.eligible(tok)) {
                continue;
            }
            Path dir = dbRoot.resolve(tok.getDirName());
            Policy local = Policy.read(dir);
            Map<String, Object> rem = remote.get(name) instanceof Map<?, ?> m ? (Map<String, Object>) m : null;
            Map<String, Object> syn = synced.get(name) instanceof Map<?, ?> m ? (Map<String, Object>) m : null;
            Policy synP = syn == null || Boolean.TRUE.equals(syn.get("dropped")) ? null : Policy.fromJson(syn);
            boolean changedHere = syn == null ? local != null : !(local == null ? synP == null : local.sameAs(synP));
            if (changedHere) {
                Map<String, Object> e = local == null ? new LinkedHashMap<>() : local.toJson();
                if (local == null) {
                    e.put("dropped", true);
                }
                e.put("at", now);
                e.put("by", cfg.node);
                publish.put(name, e);
                synced.put(name, e);
                events.event(name, null, "policy", "shared: " + (local == null ? "dropped" : local.text()));
            } else if (rem != null && Json.num(rem.get("at"), 0) > (syn == null ? -1 : Json.num(syn.get("at"), 0))) {
                Policy remP = Boolean.TRUE.equals(rem.get("dropped")) ? null : Policy.fromJson(rem);
                if (remP == null) {
                    Policy.delete(dir);
                } else {
                    remP.write(dir);
                }
                synced.put(name, rem);
                events.event(name, null, "policy", "from " + Json.str(rem.get("by"), "?") + ": " + (remP == null ? "dropped" : remP.text()));
            }
        }
        if (!publish.isEmpty()) {
            updateJson(key, m -> m.putAll(publish));
        }
        state.write("policy-sync.json", synced);
    }

    /** read-modify-write a small JSON object with conditional puts (retried on a lost race) */
    private void updateJson(String key, Consumer<Map<String, Object>> f) throws IOException {
        for (int attempt = 0; ; attempt++) {
            S3.Response r = s3.get(key);
            Map<String, Object> m = r == null ? new LinkedHashMap<>() : Json.obj(r.text());
            f.accept(m);
            try {
                s3.put(key, Json.write(m).getBytes(StandardCharsets.UTF_8), "application/json", r == null ? null : r.etag, r == null);
                return;
            } catch (S3.S3Exception e) {
                if ((e.status != 412 && e.status != 409) || attempt > 8) {
                    throw e;
                }
            }
        }
    }
}
