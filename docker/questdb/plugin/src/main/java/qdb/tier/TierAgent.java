package qdb.tier;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.sql.Record;
import io.questdb.cairo.sql.RecordCursor;
import io.questdb.cairo.sql.RecordCursorFactory;
import io.questdb.log.Log;
import io.questdb.log.LogFactory;
import io.questdb.std.ObjHashSet;
import qdb.pubsub.RowDigest;

import java.io.Closeable;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.nio.file.attribute.FileTime;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.concurrent.Callable;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.function.Consumer;

/**
 * Cold storage for open-source QuestDB, modelled on Enterprise 4.0's storage policies: old Parquet
 * partitions move to object storage once, and every node of the cluster serves them from there.
 *
 * <p>One node holds a lease in the bucket and is the <b>leader</b>: it (optionally) converts
 * partitions to Parquet, uploads sealed Parquet partitions under immutable, content-addressed keys,
 * and records each in the table's manifest with a row count and a value digest. Every node, the
 * leader included, then <b>adopts</b> manifest entries: it detaches its local partition, attaches
 * one whose {@code data.parquet} is a symlink into the read-only bucket mount, and keeps it only if
 * the attached partition reads back exactly the manifest's rows and digest. Anything else rolls back
 * to the local copy. A node with no copy of an old partition gets it from the bucket the same way.
 *
 * <p>Object layout under {@code QDB_TIER_S3_PREFIX}:
 * <pre>
 *   _qdb/leader.json                      lease
 *   _qdb/policies.json                    storage policies, synced with every node's _storage_policy
 *   _qdb/nodes/&lt;node&gt;.json                heartbeat + the objects the node reads
 *   _qdb/snapshots/latest.json, *.tar     bootstrap snapshots
 *   &lt;table&gt;/_qdb/manifest.json            partitions: key, sha256, rows, digest; retired objects
 *   &lt;table&gt;/&lt;partition&gt;/data-&lt;sha&gt;.parquet  immutable partition files
 * </pre>
 */
public final class TierAgent implements Closeable {
    static final String LOG_TABLE = "tier_log";
    private static final Log LOG = LogFactory.getLog("tier");
    private static volatile TierAgent instance;

    final TierConfig cfg;
    private final CairoEngine engine;
    private final S3 s3;
    private final Path dbRoot;
    private final Path root;
    private final Path stateDir;
    private final Path backupDir;
    private final Path mount;
    private final ScheduledExecutorService exec = Executors.newSingleThreadScheduledExecutor(r -> {
        Thread t = new Thread(r, "qdb-tier");
        t.setDaemon(true);
        return t;
    });
    private Sql sql; // agent thread only
    private final Set<String> reported = new HashSet<>();

    private volatile boolean leader;
    private long leaseUntil; // agent thread only: our lease is valid until then (local clock)
    private volatile long lastCycleAt;
    private volatile long lastCycleMillis;
    private volatile String lastError = "";
    private volatile Map<String, Object> lastSummary = Map.of();
    private volatile boolean closed;
    private volatile List<String> missingObjects = List.of();

    public TierAgent(CairoEngine engine, TierConfig cfg) {
        cfg.validate();
        this.cfg = cfg;
        this.engine = engine;
        this.s3 = cfg.s3();
        this.dbRoot = Path.of(engine.getConfiguration().getDbRoot()).toAbsolutePath();
        this.root = dbRoot.getParent();
        this.stateDir = root.resolve(".tier");
        this.backupDir = stateDir.resolve("backup");
        this.mount = Path.of(cfg.mount).toAbsolutePath();
    }

    static TierAgent get() {
        return instance;
    }

    public void start() throws IOException {
        Files.createDirectories(backupDir);
        // lets ALTER TABLE ... SET STORAGE POLICY(... TO REMOTE ..., DROP REMOTE ...) through
        Core.enableRemoteStages();
        exec.execute(() -> {
            sql = new Sql(engine);
            try {
                if (cfg.eventLog) {
                    sql.exec("CREATE TABLE IF NOT EXISTS " + LOG_TABLE + " (ts TIMESTAMP, node SYMBOL, tbl SYMBOL, part VARCHAR, "
                            + "action SYMBOL, detail VARCHAR) TIMESTAMP(ts) PARTITION BY DAY TTL 30 DAYS WAL");
                }
            } catch (Throwable t) {
                LOG.error().$("cannot create ").$(LOG_TABLE).$(": ").$(t.getMessage()).$();
            }
            recover();
            checkRefs();
        });
        exec.scheduleWithFixedDelay(this::cycleQuietly, cfg.startDelaySeconds, cfg.intervalSeconds, TimeUnit.SECONDS);
        instance = this; // SQL functions reach the agent only once its thread is set up (tasks run in order)
        LOG.info().$("cold storage on [node=").$(cfg.node).$(", role=").$(cfg.role).$(", bucket=").$(cfg.bucket)
                .$(", prefix=").$(cfg.prefix).$(", mount=").$(mount.toString()).$(']').$();
    }

    @Override
    public void close() {
        closed = true;
        exec.shutdownNow();
        try {
            exec.awaitTermination(30, TimeUnit.SECONDS);
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
        if (instance == this) {
            instance = null;
        }
    }

    // ===================================================================== public operations (SQL functions)

    <T> T onAgent(Callable<T> task, long timeoutSeconds) throws Exception {
        Future<T> f = exec.submit(task);
        try {
            return f.get(timeoutSeconds, TimeUnit.SECONDS);
        } catch (java.util.concurrent.ExecutionException e) {
            Throwable c = e.getCause();
            throw c instanceof Exception ex ? ex : new RuntimeException(c);
        }
    }

    String runNow() throws Exception {
        return Json.write(onAgent(this::cycle, 3600));
    }

    String status() {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("node", cfg.node);
        m.put("role", cfg.role);
        m.put("leader", leader);
        m.put("bucket", cfg.bucket);
        m.put("prefix", cfg.prefix);
        m.put("mount", mount.toString());
        m.put("mountOk", Files.isDirectory(mount));
        m.put("lastCycle", lastCycleAt == 0 ? null : Partitions.iso(lastCycleAt * 1000));
        m.put("lastCycleMillis", lastCycleMillis);
        m.put("lastError", lastError);
        m.put("missingObjects", missingObjects);
        m.put("summary", lastSummary);
        return Json.write(m);
    }

    String snapshot() throws Exception {
        return onAgent(this::doSnapshot, 3600);
    }

    String rehydrate(String table, String part) throws Exception {
        return onAgent(() -> doRehydrate(table, part), 3600);
    }

    String release(String table, String part) throws Exception {
        return onAgent(() -> {
            Map<String, Object> pins = readState("pins.json");
            Object l = pins.get(table);
            if (l instanceof List<?> list) {
                List<Object> nl = new ArrayList<>(list);
                nl.remove(part);
                pins.put(table, nl);
                writeState("pins.json", pins);
            }
            event(table, part, "release", "");
            return "released " + table + " " + part + "; the next cycle may move it to remote again";
        }, 60);
    }

    // ===================================================================== the cycle

    private void cycleQuietly() {
        if (closed) {
            return;
        }
        try {
            cycle();
        } catch (Throwable t) {
            lastError = String.valueOf(t.getMessage());
            LOG.error().$("cycle failed: ").$(t.toString()).$();
        }
    }

    private Map<String, Object> cycle() throws Exception {
        long t0 = System.currentTimeMillis();
        Map<String, Object> summary = new LinkedHashMap<>();
        Map<String, Object> tables = new TreeMap<>();
        String err = "";
        try {
            leader = !cfg.role.equals("follower") && tryLease();
        } catch (IOException e) {
            leader = false;
            err = "lease: " + e.getMessage();
        }
        ObjHashSet<TableToken> tokens = new ObjHashSet<>();
        engine.getTableTokens(tokens, false);
        try {
            syncPolicies(tokens);
        } catch (IOException e) {
            err = "policy sync: " + e.getMessage();
        }
        for (int i = 0, n = tokens.size(); i < n; i++) {
            TableToken tok = tokens.get(i);
            String name = tok.getTableName();
            if (!eligible(tok)) {
                continue;
            }
            try {
                Policy p = Policy.read(dbRoot.resolve(tok.getDirName()));
                Map<String, Object> ts = table(tok, p);
                if (ts != null) {
                    tables.put(name, ts);
                }
            } catch (Throwable e) {
                err = name + ": " + e.getMessage();
                tables.put(name, Map.of("error", String.valueOf(e.getMessage())));
                LOG.error().$("table ").$(name).$(" failed: ").$(e.toString()).$();
            }
        }
        Set<String> refs = localRefs();
        try {
            heartbeat(refs);
            if (stillLeader()) {
                gc();
            }
        } catch (IOException e) {
            err = "heartbeat/gc: " + e.getMessage();
        }
        summary.put("node", cfg.node);
        summary.put("leader", leader);
        summary.put("remoteObjectsInUse", refs.size());
        summary.put("tables", tables);
        lastSummary = summary;
        lastError = err;
        lastCycleAt = System.currentTimeMillis();
        lastCycleMillis = lastCycleAt - t0;
        return summary;
    }

    /** one table: leader work (convert, upload, drop), then adoption on every node */
    private Map<String, Object> table(TableToken tok, Policy p) throws Exception {
        final String name = tok.getTableName();
        Manifest man = Manifest.load(s3, manifestKey(name));
        if (p == null && man.parts.isEmpty()) {
            return null;
        }
        Path tableDir = dbRoot.resolve(tok.getDirName());
        Set<String> pins = pins(name);
        int uploaded = 0, adopted = 0, remote = 0, dropped = 0, converted = 0, waiting = 0, diverged = 0, failed = 0;
        Map<String, long[]> digests = new HashMap<>();

        List<Map<String, Object>> parts = sql.rows("SELECT name, partitionBy, numRows, active, isParquet, maxTimestamp FROM table_partitions("
                + Sql.lit(name) + ") WHERE attached");
        Map<String, Map<String, Object>> local = new LinkedHashMap<>();
        String partitionBy = null;
        long newest = Long.MIN_VALUE;
        for (Map<String, Object> r : parts) {
            local.put((String) r.get("name"), r);
            partitionBy = (String) r.get("partitionBy");
            newest = Math.max(newest, Json.num(r.get("maxTimestamp"), Long.MIN_VALUE));
        }
        // stages are due relative to the newest row, capped at the wall clock (QuestDB's TTL rule)
        final long ref = newest == Long.MIN_VALUE ? nowMicros() : Math.min(newest, nowMicros());
        final boolean active = p != null && p.enabled;
        if (partitionBy == null) {
            partitionBy = sql.rows("SELECT partitionBy FROM tables() WHERE table_name = " + Sql.lit(name)).get(0).get("partitionBy").toString();
        }
        if (partitionBy.equals("NONE")) {
            return Map.of("error", "table is not partitioned");
        }

        // ---- DROP REMOTE: every node drops locally; the leader retires the objects
        if (active && p.dropRemote != 0) {
            Set<String> names = new HashSet<>(local.keySet());
            names.addAll(man.parts.keySet());
            for (String part : names) {
                Map<String, Object> r = local.get(part);
                if (r != null && Boolean.TRUE.equals(r.get("active"))) {
                    continue;
                }
                long[] range = Partitions.range(part, partitionBy);
                if (!Policy.due(p.dropRemote, range[0], ref)) {
                    continue;
                }
                if (r != null) {
                    // DROP REMOTE is not TTL for local data. An old partition may never
                    // have been uploaded, or may contain late writes absent from the
                    // manifest. Only retire a verified remote copy. Local versions go
                    // through upload/adoption below before a later cycle can drop them.
                    if (!Core.isRemotelyServed(engine, tok, part) || pending(tok, part) != null) {
                        continue;
                    }
                    sql.exec("ALTER TABLE " + Sql.ident(name) + " DROP PARTITION LIST " + Sql.lit(part));
                    await(name);
                    local.remove(part);
                    dropped++;
                    event(name, part, "drop", "DROP REMOTE reached");
                }
                if (man.parts.containsKey(part) && stillLeader()) {
                    man = man.update(s3, m -> m.retire(part, nowMillis()));
                }
            }
        }

        // ---- leader: convert and upload
        if (leader && active && p.hasRemote()) {
            for (Map.Entry<String, Map<String, Object>> e : local.entrySet()) {
                String part = e.getKey();
                Map<String, Object> r = e.getValue();
                if (Boolean.TRUE.equals(r.get("active")) || pins.contains(part)) {
                    continue;
                }
                long[] range = Partitions.range(part, partitionBy);
                boolean parquet = Boolean.TRUE.equals(r.get("isParquet"));
                if (!parquet && convertHere() && Policy.due(p.convertAfter(), range[0], ref)) {
                    sql.exec("ALTER TABLE " + Sql.ident(name) + " CONVERT PARTITION TO PARQUET LIST " + Sql.lit(part));
                    await(name);
                    converted++;
                    event(name, part, "convert", "");
                    parquet = true;
                }
                if (!Policy.due(p.toRemote, range[0], ref)) {
                    continue;
                }
                if (!parquet) {
                    waiting++; // the storage policy job converts it first
                    continue;
                }
                Path dir = Partitions.liveDir(tableDir, part);
                if (dir == null) {
                    continue;
                }
                Path file = dir.resolve("data.parquet");
                if (Files.isSymbolicLink(file) || !Files.exists(file)) {
                    continue; // already remote
                }
                FileTime mt = Files.getLastModifiedTime(file);
                if (System.currentTimeMillis() - mt.toMillis() < cfg.sealSeconds * 1000) {
                    waiting++;
                    continue; // not sealed yet
                }
                Map<String, Object> entry = man.parts.get(part);
                if (entry != null) {
                    long[] d = digest(name, range, entry.get("schema"));
                    if (Json.num(entry.get("rows"), -1) == d[0] && Json.num(entry.get("digest"), 0) == d[1]) {
                        digests.put(part, d);
                        continue; // the bucket already has these rows; adopt below
                    }
                }
                long[] d = digest(name, range, null);
                if (!stillLeader()) {
                    break;
                }
                String sha = S3.sha256Hex(file);
                long size = Files.size(file);
                String key = name + "/" + part + "/data-" + sha.substring(0, 16) + ".parquet";
                if (s3.head(cfg.prefix + key) != size) {
                    s3.putFile(cfg.prefix + key, file, sha);
                }
                Map<String, Object> ne = new LinkedHashMap<>();
                ne.put("key", key);
                ne.put("sha256", sha);
                ne.put("size", size);
                ne.put("rows", d[0]);
                ne.put("digest", d[1]);
                ne.put("schema", Fingerprint.schema(engine, tok));
                ne.put("symbols", Fingerprint.symbols(engine, tok));
                ne.put("from", Partitions.iso(range[0]));
                ne.put("to", Partitions.iso(range[1]));
                ne.put("by", cfg.node);
                ne.put("at", Partitions.iso(nowMicros()));
                if (!stillLeader()) {
                    break; // uploaded but not published: an orphan, retired by the next leader's GC
                }
                man = man.update(s3, m -> m.put(part, ne, nowMillis()));
                uploaded++;
                event(name, part, "upload", key + " rows=" + d[0] + " bytes=" + size);
            }
        }

        // ---- every node: adopt the manifest
        Set<String> failedKeys = failedKeys();
        for (Map.Entry<String, Map<String, Object>> e : man.parts.entrySet()) {
            String part = e.getKey();
            Map<String, Object> entry = e.getValue();
            String key = Json.str(entry.get("key"), "");
            Map<String, Object> r = local.get(part);
            if (r != null && Boolean.TRUE.equals(r.get("active"))) {
                continue;
            }
            Path target = mount.resolve(cfg.prefix + key);
            Path dir = Partitions.liveDir(tableDir, part);
            Adopt res;
            if (dir != null && r != null && isLinkedTo(dir, target)) {
                Map<String, Object> pend = pending(tok, part);
                if (pend == null && Core.isRemotelyServed(engine, tok, part)) {
                    remote++;
                    continue;
                }
                // switched (or attached) but not verified yet: a crash or an error came in between
                res = finish(tok, tableDir, part, partitionBy, entry, pend);
            } else {
                if (pins.contains(part)) {
                    continue;
                }
                if (failedKeys.contains(key)) {
                    failed++; // verified once and refused; see tier_log
                    continue;
                }
                long[] range = Partitions.range(part, partitionBy);
                // Even already-expired local partitions must be uploaded and verified
                // before DROP REMOTE may remove them on the next cycle.
                long[] stamp = null;
                if (r != null) {
                    // the version first, then its rows: the switch refuses if the partition moved on in between
                    stamp = Core.stamp(engine, tok, part);
                    long[] d = digest(name, range, entry.get("schema"));
                    if (stamp == null || d[0] != Json.num(entry.get("rows"), -1) || d[1] != Json.num(entry.get("digest"), 0)) {
                        diverged++;
                        reportOnce(name, part, "diverged", key + ": local rows=" + d[0] + " digest=" + d[1]
                                + ", bucket rows=" + entry.get("rows") + " digest=" + entry.get("digest") + "; keeping the local copy");
                        continue;
                    }
                }
                res = adopt(tok, tableDir, part, partitionBy, entry, r, stamp);
            }
            switch (res.outcome) {
                case ADOPTED -> {
                    adopted++;
                    remote++;
                }
                case RETRY -> waiting++;
                case REFUSED -> {
                    failed++;
                    markFailed(key, res.why);
                }
            }
        }
        Map<String, Object> s = new LinkedHashMap<>();
        s.put("policy", p == null ? "OFF" : p.text());
        s.put("manifest", man.parts.size());
        s.put("remote", remote);
        s.put("uploaded", uploaded);
        s.put("adopted", adopted);
        s.put("converted", converted);
        s.put("dropped", dropped);
        s.put("waiting", waiting);
        s.put("diverged", diverged);
        s.put("failed", failed);
        return s;
    }

    enum Outcome { ADOPTED, RETRY, REFUSED }

    record Adopt(Outcome outcome, String why) {
        static final Adopt OK = new Adopt(Outcome.ADOPTED, null);

        static Adopt retry(String why) {
            return new Adopt(Outcome.RETRY, why);
        }

        static Adopt refused(String why) {
            return new Adopt(Outcome.REFUSED, why);
        }
    }

    /**
     * Serve a partition from the bucket mount. The caller has checked that the local copy (if any)
     * holds exactly the manifest's rows, as of {@code stamp}. Here: the table's schema and symbol
     * tables must agree with the uploader's (Parquet partitions keep symbol keys, read through this
     * node's symbol table), then QuestDB switches the partition to the remote file in one
     * transaction, without the partition ever going missing for readers, and refuses if the
     * partition changed after {@code stamp}. The switched partition is then read back
     * ({@link #finish}); until that passes, the old copy is kept as hard links and the partition is
     * recorded as pending, so a crash in between is finished by the next cycle.
     */
    private Adopt adopt(TableToken tok, Path tableDir, String part, String partitionBy, Map<String, Object> entry,
                        Map<String, Object> local, long[] stamp) throws Exception {
        final String name = tok.getTableName();
        final long size = Json.num(entry.get("size"), -1);
        final Path target = mount.resolve(cfg.prefix + Json.str(entry.get("key"), ""));
        String sch = Fingerprint.schemaMatch(engine, tok, entry.get("schema"));
        if (sch != null) {
            return Adopt.refused(sch);
        }
        String sym = Fingerprint.symbolsMatch(engine, tok, entry.get("symbols"));
        if (sym != null) {
            return Adopt.refused(sym + "; bootstrap this node from a snapshot of a node that reads the bucket (tier_snapshot)");
        }
        if (!mountShows(target, size)) {
            reportOnce(name, part, "mount_wait", target + " not visible yet");
            return Adopt.retry("mount");
        }
        if (local != null) {
            // the directory of exactly the version that was verified (stamp[0] is its name txn)
            Path live = tableDir.resolve(stamp[0] < 0 ? part : part + "." + stamp[0]);
            Path backup = backupDir.resolve(tok.getDirName()).resolve(part + "@" + nowMillis());
            try {
                Partitions.linkTree(live, backup); // hard links: free, and survive QuestDB purging the old version
            } catch (NoSuchFileException e) {
                Partitions.deleteTree(backup); // a newer version replaced it meanwhile (conversion, late rows)
                return Adopt.retry("partition changed while it was being backed up");
            }
            Map<String, Object> pend = setPending(tok, part, backup, Files.exists(backup.resolve("_pm")));
            int rc;
            try {
                rc = Core.switchToRemote(engine, tok, part, target.toString(), stamp);
            } catch (RuntimeException e) {
                rc = Integer.MIN_VALUE;
                LOG.error().$("switch failed [table=").$(name).$(", partition=").$(part).$("]: ").$(e.toString()).$();
            }
            if (rc == Core.OK && part.equals(cfg.testCrashAfterSwitch)) {
                Runtime.getRuntime().halt(9);
            }
            if (rc != Core.OK) {
                if (isLinkedTo(Partitions.liveDir(tableDir, part), target)) {
                    return finish(tok, tableDir, part, partitionBy, entry, pend); // the commit happened after all
                }
                clearPending(tok, part);
                Partitions.deleteTree(backup);
                return Adopt.retry(Core.describe(rc));
            }
            return finish(tok, tableDir, part, partitionBy, entry, pend);
        }
        // not here at all (a gap, or a node that joined late): attach the remote file, then mark it remote
        Map<String, Object> pend = setPending(tok, part, null, true);
        Path attachable = tableDir.resolve(part + ".attachable");
        Partitions.deleteTree(attachable);
        Files.createDirectories(attachable);
        Files.createSymbolicLink(attachable.resolve("data.parquet"), target);
        try {
            sql.exec("ALTER TABLE " + Sql.ident(name) + " ATTACH PARTITION LIST " + Sql.lit(part));
            await(name);
        } catch (Exception e) {
            Partitions.deleteTree(attachable);
            clearPending(tok, part);
            return Adopt.refused("attach failed: " + e.getMessage());
        }
        return finish(tok, tableDir, part, partitionBy, entry, pend);
    }

    /**
     * Second half of {@link #adopt}, also run for a partition found switched but still pending: make
     * sure QuestDB flags it remote (an attached partition is not yet), read it back, and keep it or
     * put the local copy back.
     */
    private Adopt finish(TableToken tok, Path tableDir, String part, String partitionBy, Map<String, Object> entry,
                         Map<String, Object> pend) throws Exception {
        final String name = tok.getTableName();
        final String key = Json.str(entry.get("key"), "");
        final Path target = mount.resolve(cfg.prefix + key);
        final Path backup = pend == null || Json.str(pend.get("backup"), "").isEmpty() ? null : Path.of(Json.str(pend.get("backup"), ""));
        if (!Core.isRemotelyServed(engine, tok, part)) {
            // attached from the bucket (or found linked without the flag): QuestDB must know the file is
            // read-only before anything can write to it, so flag it now, or give the partition up
            long[] stamp = Core.stamp(engine, tok, part);
            int rc = stamp == null ? Core.SKIPPED : Core.switchToRemote(engine, tok, part, target.toString(), stamp);
            if (rc != Core.OK) {
                rollback(tok, tableDir, part, backup, pend, "could not flag the partition remote: " + Core.describe(rc));
                return Adopt.retry(Core.describe(rc));
            }
        }
        long[] range = Partitions.range(part, partitionBy);
        long rows = Json.num(entry.get("rows"), -1);
        long dig = Json.num(entry.get("digest"), 0);
        long[] d = digest(name, range, entry.get("schema"));
        if (d[0] == rows && d[1] == dig && !part.equals(cfg.testFailVerify)) {
            if (backup != null) {
                Partitions.deleteTree(backup);
            }
            clearPending(tok, part);
            event(name, part, "adopt", key + (pend != null && backup == null ? " (was missing here)" : ""));
            return Adopt.OK;
        }
        String why = "verify failed: read rows=" + d[0] + " digest=" + d[1] + ", manifest rows=" + rows + " digest=" + dig;
        rollback(tok, tableDir, part, backup, pend, why);
        return Adopt.refused(why);
    }

    /** put the node's own copy back (or drop a partition that came only from the bucket) */
    private void rollback(TableToken tok, Path tableDir, String part, Path backup, Map<String, Object> pend, String why) throws Exception {
        final String name = tok.getTableName();
        event(name, part, "rollback", why);
        if (Core.isRemotelyServed(engine, tok, part)) {
            Path copy = stageLocalCopy(tok, tableDir, part);
            int rc = Core.switchToLocal(engine, tok, part, copy.toString());
            Files.deleteIfExists(copy);
            if (rc != Core.OK) {
                throw new IllegalStateException("rollback: " + Core.describe(rc) + "; retried next cycle");
            }
        }
        if (backup == null) {
            if (hasPartition(name, part)) {
                sql.exec("ALTER TABLE " + Sql.ident(name) + " DROP PARTITION LIST " + Sql.lit(part));
                await(name);
            }
        } else if (Files.isDirectory(backup)) {
            if (hasPartition(name, part)) {
                sql.exec("ALTER TABLE " + Sql.ident(name) + " DETACH PARTITION LIST " + Sql.lit(part));
                await(name);
            }
            Path detached = tableDir.resolve(part + ".detached");
            // DETACH wrote the partition's table metadata (_meta, _cv, _txn) next to it: the backup needs them to attach
            if (Files.isDirectory(detached)) {
                try (DirectoryStream<Path> ds = Files.newDirectoryStream(detached, "_*")) {
                    for (Path f : ds) {
                        if (!f.getFileName().toString().equals("_pm") && Files.isRegularFile(f)) {
                            Files.copy(f, backup.resolve(f.getFileName().toString()), StandardCopyOption.REPLACE_EXISTING);
                        }
                    }
                }
                Partitions.deleteTree(detached);
            }
            if (pend != null && Boolean.FALSE.equals(pend.get("parquet"))) {
                // a native partition: a staged data.parquet next to its columns would make ATTACH read it as Parquet
                Files.deleteIfExists(backup.resolve("data.parquet"));
                Files.deleteIfExists(backup.resolve("_pm"));
            }
            restoreBackup(name, tableDir, part, backup);
        }
        clearPending(tok, part);
    }

    /** a copy of a remote partition's file on the database's file system, made without the table writer */
    private Path stageLocalCopy(TableToken tok, Path tableDir, String part) throws IOException {
        Path live = Partitions.liveDir(tableDir, part);
        if (live == null) {
            throw new IOException("no partition directory for " + tok.getTableName() + " " + part);
        }
        Path stage = stateDir.resolve("stage");
        Files.createDirectories(stage);
        Path copy = stage.resolve(tok.getDirName() + "-" + part + ".parquet");
        Files.copy(live.resolve("data.parquet"), copy, StandardCopyOption.REPLACE_EXISTING); // follows the link
        return copy;
    }

    private static boolean isLinkedTo(Path dir, Path target) throws IOException {
        if (dir == null) {
            return false;
        }
        Path f = dir.resolve("data.parquet");
        return Files.isSymbolicLink(f) && Files.readSymbolicLink(f).equals(target);
    }

    private boolean mountShows(Path target, long size) throws InterruptedException {
        long deadline = System.currentTimeMillis() + cfg.mountWaitSeconds * 1000;
        while (true) {
            try {
                if (Files.size(target) == size) {
                    return true;
                }
            } catch (IOException ignored) {
            }
            if (System.currentTimeMillis() > deadline) {
                return false;
            }
            Thread.sleep(500);
        }
    }

    private void restoreBackup(String name, Path tableDir, String part, Path backup) throws Exception {
        Path attachable = tableDir.resolve(part + ".attachable");
        Partitions.deleteTree(attachable);
        Files.move(backup, attachable, StandardCopyOption.ATOMIC_MOVE);
        if (Files.exists(attachable.resolve("data.parquet"))) {
            Files.deleteIfExists(attachable.resolve("_pm")); // rebuilt on attach
        }
        sql.exec("ALTER TABLE " + Sql.ident(name) + " ATTACH PARTITION LIST " + Sql.lit(part));
        await(name);
        event(name, part, "restore", "local copy re-attached");
    }

    private boolean hasPartition(String name, String part) throws Exception {
        return !sql.rows("SELECT name FROM table_partitions(" + Sql.lit(name) + ") WHERE attached AND name = " + Sql.lit(part)).isEmpty();
    }

    // pending adoptions: switched (or about to be) but not verified; survives restarts

    private Map<String, Object> setPending(TableToken tok, String part, Path backup, boolean parquet) throws IOException {
        Map<String, Object> all = readState("pending.json");
        Map<String, Object> e = new LinkedHashMap<>();
        e.put("backup", backup == null ? "" : backup.toString());
        e.put("parquet", parquet);
        all.put(tok.getDirName() + "/" + part, e);
        writeState("pending.json", all);
        return e;
    }

    @SuppressWarnings("unchecked")
    private Map<String, Object> pending(TableToken tok, String part) throws IOException {
        return readState("pending.json").get(tok.getDirName() + "/" + part) instanceof Map<?, ?> m ? (Map<String, Object>) m : null;
    }

    private void clearPending(TableToken tok, String part) throws IOException {
        Map<String, Object> all = readState("pending.json");
        if (all.remove(tok.getDirName() + "/" + part) != null) {
            writeState("pending.json", all);
        }
    }

    /**
     * startup: a crash in the middle of a rollback can leave a partition detached with its copy in
     * the backup; put it back. Everything else pending is finished by the next cycle.
     */
    @SuppressWarnings("unchecked")
    private void recover() {
        try {
            Map<String, Object> all = readState("pending.json");
            for (Map.Entry<String, Object> e : all.entrySet()) {
                String k = e.getKey();
                int slash = k.indexOf('/');
                TableToken tok = engine.getTableTokenByDirName(k.substring(0, slash));
                String part = k.substring(slash + 1);
                Map<String, Object> pend = (Map<String, Object>) e.getValue();
                String b = Json.str(pend.get("backup"), "");
                if (tok != null && !b.isEmpty() && Files.isDirectory(Path.of(b)) && !hasPartition(tok.getTableName(), part)) {
                    Path tableDir = dbRoot.resolve(tok.getDirName());
                    Partitions.deleteTree(tableDir.resolve(part + ".detached"));
                    restoreBackup(tok.getTableName(), tableDir, part, Path.of(b));
                    clearPending(tok, part);
                }
            }
        } catch (Throwable t) {
            LOG.error().$("recovery: ").$(t.toString()).$();
        }
    }

    private String doRehydrate(String table, String part) throws Exception {
        TableToken tok = engine.getTableTokenIfExists(table);
        if (tok == null) {
            throw new IllegalArgumentException("table does not exist: " + table);
        }
        Map<String, Object> pins = readState("pins.json");
        List<Object> l = pins.get(table) instanceof List<?> x ? new ArrayList<>(x) : new ArrayList<>();
        if (!l.contains(part)) {
            l.add(part);
        }
        pins.put(table, l);
        writeState("pins.json", pins);
        if (!hasPartition(table, part)) {
            throw new IllegalArgumentException("no such partition: " + table + " " + part);
        }
        if (!Core.isRemotelyServed(engine, tok, part)) {
            return "already local (now pinned on " + cfg.node + "): " + table + " " + part;
        }
        Path copy = stageLocalCopy(tok, dbRoot.resolve(tok.getDirName()), part);
        int rc = Core.switchToLocal(engine, tok, part, copy.toString());
        Files.deleteIfExists(copy);
        if (rc != Core.OK) {
            throw new IllegalStateException(Core.describe(rc));
        }
        event(table, part, "rehydrate", "local copy; pinned on this node");
        return "rehydrated " + table + " " + part + " (pinned on " + cfg.node + "; tier_release() to undo)";
    }

    // ===================================================================== digests

    /**
     * {rows, digest} of a partition's rows, in order, as this node reads them now. With a manifest
     * schema only its columns count (a column added later holds no data in that file); null = all.
     */
    private long[] digest(String table, long[] range, Object schema) throws Exception {
        String cols = "*";
        if (schema instanceof List<?> l) {
            StringBuilder b = new StringBuilder();
            for (Object o : l) {
                String c = String.valueOf(((List<?>) o).get(1));
                b.append(b.length() > 0 ? "," : "").append(Sql.ident(c));
            }
            cols = b.toString();
        }
        RowDigest rd;
        try (RecordCursorFactory f = engine.select("SELECT " + cols + " FROM " + Sql.ident(table) + " LIMIT 0", sql.ctx())) {
            rd = RowDigest.of(f.getMetadata());
        } catch (io.questdb.griffin.SqlException e) {
            return new long[]{-1, 0}; // a column of the file is missing here
        }
        String q = "SELECT " + rd.selectList() + " FROM " + Sql.ident(table) + " WHERE " + rd.timestampColumn() + " >= "
                + Sql.lit(Partitions.iso(range[0])) + " AND " + rd.timestampColumn() + " < " + Sql.lit(Partitions.iso(range[1]));
        long n = 0, acc = 0;
        try (RecordCursorFactory f = engine.select(q, sql.ctx()); RecordCursor c = f.getCursor(sql.ctx())) {
            Record r = c.getRecord();
            while (c.hasNext()) {
                acc = RowDigest.next(acc, rd.hash(r));
                n++;
            }
        }
        return new long[]{n, acc};
    }

    private void await(String table) {
        engine.awaitTable(table, 120, TimeUnit.SECONDS);
    }

    // ===================================================================== lease, heartbeat, gc

    /**
     * Fencing for leader-only writes: a cycle can run longer than the lease (large uploads), so
     * every upload, manifest change and delete first checks that the lease still has at least half
     * its length to run, renewing it otherwise. A leader that lost it stops leader work at once.
     */
    private boolean stillLeader() {
        if (!leader) {
            return false;
        }
        if (nowMillis() < leaseUntil - cfg.leaseSeconds * 500) {
            return true;
        }
        try {
            leader = tryLease();
        } catch (Exception e) {
            leader = false;
        }
        if (!leader) {
            event(null, null, "lease", "lost during a cycle; leader work stopped");
        }
        return leader;
    }

    private boolean tryLease() throws IOException, InterruptedException {
        String key = cfg.prefix + "_qdb/leader.json";
        S3.Response cur = s3.get(key);
        long now = nowMillis();
        leaseUntil = 0;
        Map<String, Object> l = new LinkedHashMap<>();
        l.put("node", cfg.node);
        l.put("until", now + cfg.leaseSeconds * 1000);
        if (cur == null) {
            l.put("since", now);
            try {
                s3.put(key, Json.write(l).getBytes(StandardCharsets.UTF_8), "application/json", null, true);
            } catch (S3.S3Exception e) {
                if (e.status == 412 || e.status == 409) {
                    return false;
                }
                throw e;
            }
        } else {
            Map<String, Object> m = Json.obj(cur.text());
            String holder = Json.str(m.get("node"), "");
            boolean mine = holder.equals(cfg.node);
            if (!mine && Json.num(m.get("until"), 0) > now) {
                return false;
            }
            l.put("since", mine ? Json.num(m.get("since"), now) : now);
            try {
                s3.put(key, Json.write(l).getBytes(StandardCharsets.UTF_8), "application/json", cur.etag, false);
            } catch (S3.S3Exception e) {
                if (e.status == 412 || e.status == 409) {
                    return false;
                }
                throw e;
            }
            if (!mine) {
                event(null, null, "lease", "took over from " + (holder.isEmpty() ? "nobody" : holder));
            }
        }
        if (cur == null || !cfg.node.equals(Json.str(Json.obj(cur.text()).get("node"), ""))) {
            // taking over: let a racing writer's PUT land too, then see who won. Stores that ignore
            // conditional headers (rclone serve s3, some gateways) still settle on one leader this way.
            Thread.sleep(2000);
        }
        S3.Response chk = s3.get(key);
        boolean won = chk != null && cfg.node.equals(Json.str(Json.obj(chk.text()).get("node"), ""));
        if (won) {
            leaseUntil = now + cfg.leaseSeconds * 1000;
        }
        return won;
    }

    private void heartbeat(Set<String> refs) throws IOException {
        Map<String, Object> h = new LinkedHashMap<>();
        h.put("node", cfg.node);
        h.put("at", nowMillis());
        h.put("leader", leader);
        h.put("refs", new ArrayList<>(refs));
        s3.put(cfg.prefix + "_qdb/nodes/" + cfg.node + ".json", Json.write(h).getBytes(StandardCharsets.UTF_8),
                "application/json", null, false);
    }

    /**
     * startup: every object this node's partitions read must still be in the bucket. One can be gone
     * when the node was away longer than QDB_TIER_NODE_TIMEOUT_SECONDS (GC no longer waited for it):
     * queries on that partition then fail with an error, and the node should be re-bootstrapped.
     */
    private void checkRefs() {
        List<String> missing = new ArrayList<>();
        for (String k : localRefs()) {
            try {
                if (s3.head(cfg.prefix + k) < 0) {
                    missing.add(k);
                    event(null, null, "missing_object", k + ": gone from the bucket; re-bootstrap this node (QDB_TIER_BOOTSTRAP)");
                }
            } catch (IOException e) {
                LOG.error().$("cannot check ").$(k).$(": ").$(e.getMessage()).$();
                return; // bucket unreachable: nothing to conclude
            }
        }
        missingObjects = missing;
    }

    /** keys (relative to the prefix) this node's partitions read through the mount */
    private Set<String> localRefs() {
        Set<String> refs = new HashSet<>();
        Path base = mount.resolve(cfg.prefix.isEmpty() ? "." : cfg.prefix).normalize();
        try (DirectoryStream<Path> tables = Files.newDirectoryStream(dbRoot)) {
            for (Path t : tables) {
                if (!Files.isDirectory(t)) {
                    continue;
                }
                try (DirectoryStream<Path> parts = Files.newDirectoryStream(t)) {
                    for (Path p : parts) {
                        Path f = p.resolve("data.parquet");
                        if (Files.isSymbolicLink(f)) {
                            Path target = Files.readSymbolicLink(f).normalize();
                            if (target.startsWith(base)) {
                                refs.add(base.relativize(target).toString());
                            }
                        }
                    }
                } catch (IOException ignored) {
                }
            }
        } catch (IOException ignored) {
        }
        // backups and pins are local files; nothing else references the bucket
        return refs;
    }

    /** delete retired objects (and orphans) no live node reads, after the grace period */
    private void gc() throws IOException {
        long now = nowMillis();
        Set<String> inUse = new HashSet<>();
        for (String k : s3.list(cfg.prefix + "_qdb/nodes/")) {
            S3.Response r = s3.get(k);
            if (r == null) {
                continue;
            }
            Map<String, Object> h = Json.obj(r.text());
            if (now - Json.num(h.get("at"), 0) > cfg.nodeTimeoutSeconds * 1000) {
                continue; // gone too long: on return it finds its missing objects (checkRefs) and must re-bootstrap
            }
            if (h.get("refs") instanceof List<?> l) {
                for (Object o : l) {
                    inUse.add(String.valueOf(o));
                }
            }
        }
        // the newest snapshot's partitions point at objects too: a node bootstrapped from it needs them
        S3.Response snap = s3.get(cfg.prefix + "_qdb/snapshots/latest.json");
        String latestTar = null;
        if (snap != null) {
            Map<String, Object> l = Json.obj(snap.text());
            latestTar = Json.str(l.get("key"), null);
            if (l.get("refs") instanceof List<?> refs) {
                for (Object o : refs) {
                    inUse.add(String.valueOf(o));
                }
            }
        }
        // older snapshot tars are superseded once the grace period is over
        for (String k : s3.list(cfg.prefix + "_qdb/snapshots/")) {
            String rel = k.substring(cfg.prefix.length());
            if (rel.endsWith(".tar") && !rel.equals(latestTar) && snap != null
                    && now - Json.num(Json.obj(snap.text()).get("atMillis"), now) >= cfg.gcGraceSeconds * 1000 && stillLeader()) {
                s3.delete(k);
                event(null, null, "gc", rel);
            }
        }
        Set<String> tablesSeen = new HashSet<>();
        for (String k : s3.list(cfg.prefix)) {
            String rel = k.substring(cfg.prefix.length());
            int slash = rel.indexOf('/');
            if (slash < 0 || rel.startsWith("_qdb/")) {
                continue;
            }
            tablesSeen.add(rel.substring(0, slash));
        }
        for (String table : tablesSeen) {
            Manifest man = Manifest.load(s3, manifestKey(table));
            Set<String> live = new HashSet<>();
            for (Map<String, Object> e : man.parts.values()) {
                live.add(Json.str(e.get("key"), ""));
            }
            Set<String> retired = new HashSet<>(man.retired.keySet());
            List<String> orphans = new ArrayList<>();
            for (String k : s3.list(cfg.prefix + table + "/")) {
                String rel = k.substring(cfg.prefix.length());
                if (rel.contains("/_qdb/") || live.contains(rel) || retired.contains(rel)) {
                    continue;
                }
                orphans.add(rel);
            }
            List<String> delete = new ArrayList<>();
            for (Map.Entry<String, Long> e : man.retired.entrySet()) {
                if (now - e.getValue() >= cfg.gcGraceSeconds * 1000 && !inUse.contains(e.getKey()) && !live.contains(e.getKey())) {
                    delete.add(e.getKey());
                }
            }
            if (delete.isEmpty() && orphans.isEmpty()) {
                continue;
            }
            if (!stillLeader()) {
                return;
            }
            for (String k : delete) {
                s3.delete(cfg.prefix + k);
                event(table, null, "gc", k);
            }
            man.update(s3, m -> {
                for (String k : delete) {
                    m.retired.remove(k);
                }
                for (String k : orphans) {
                    m.retired.putIfAbsent(k, now);
                }
            });
        }
    }

    // ===================================================================== snapshots

    private String doSnapshot() throws Exception {
        Path tar = stateDir.resolve("snapshot-" + nowMillis() + ".tar");
        Path ckpt = Path.of(engine.getConfiguration().getCheckpointRoot().toString()).toAbsolutePath();
        sql.exec("CHECKPOINT CREATE");
        final Set<String> refs = localRefs(); // as of the checkpoint: what the snapshot's symlinks point at
        try {
            run(List.of("tar", "--sparse", "-C", root.toString(), "-cf", tar.toString(),
                    dbRoot.getFileName().toString(), root.relativize(ckpt).toString()));
        } finally {
            sql.exec("CHECKPOINT RELEASE");
        }
        try {
            String sha = S3.sha256Hex(tar);
            long size = Files.size(tar);
            String key = "_qdb/snapshots/" + Partitions.iso(nowMicros()).replace(":", "") + "-" + cfg.node + ".tar";
            s3.putFile(cfg.prefix + key, tar, sha);
            Map<String, Object> l = new LinkedHashMap<>();
            l.put("key", key);
            l.put("sha256", sha);
            l.put("size", size);
            l.put("node", cfg.node);
            l.put("at", Partitions.iso(nowMicros()));
            l.put("atMillis", nowMillis());
            l.put("refs", new ArrayList<>(refs));
            s3.put(cfg.prefix + "_qdb/snapshots/latest.json", Json.write(l).getBytes(StandardCharsets.UTF_8), "application/json", null, false);
            event(null, null, "snapshot", key + " bytes=" + size);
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

    // ===================================================================== policies, state, log

    /**
     * Keep every node's {@code _storage_policy} files and the bucket's registry in step: a policy
     * changed on a node (ALTER TABLE ... SET / DROP STORAGE POLICY) is published; one changed
     * elsewhere is written here. The policy is then the same cluster-wide, like Enterprise's
     * replicated table metadata, and survives a leader change.
     */
    @SuppressWarnings("unchecked")
    private void syncPolicies(ObjHashSet<TableToken> tokens) throws IOException {
        String key = cfg.prefix + "_qdb/policies.json";
        S3.Response r = s3.get(key);
        Map<String, Object> remote = r == null ? new LinkedHashMap<>() : Json.obj(r.text());
        Map<String, Object> synced = readState("policy-sync.json");
        Map<String, Object> publish = new LinkedHashMap<>();
        long now = nowMillis();
        for (int i = 0, n = tokens.size(); i < n; i++) {
            TableToken tok = tokens.get(i);
            String name = tok.getTableName();
            if (!eligible(tok)) {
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
                event(name, null, "policy", "shared: " + (local == null ? "dropped" : local.text()));
            } else if (rem != null && Json.num(rem.get("at"), 0) > (syn == null ? -1 : Json.num(syn.get("at"), 0))) {
                Policy remP = Boolean.TRUE.equals(rem.get("dropped")) ? null : Policy.fromJson(rem);
                if (remP == null) {
                    Policy.delete(dir);
                } else {
                    remP.write(dir);
                }
                synced.put(name, rem);
                event(name, null, "policy", "from " + Json.str(rem.get("by"), "?") + ": " + (remP == null ? "dropped" : remP.text()));
            }
        }
        if (!publish.isEmpty()) {
            updateJson(key, m -> m.putAll(publish));
        }
        writeState("policy-sync.json", synced);
    }

    private static boolean eligible(TableToken tok) {
        String name = tok.getTableName();
        return tok.isWal() && !tok.isSystem() && !tok.isMatView() && !tok.isView() && !name.equals(LOG_TABLE) && !name.startsWith("sys.");
    }

    /** does this agent convert to Parquet, or does the server's storage policy job? */
    private boolean convertHere() {
        if (cfg.convert.equals("true")) {
            return true;
        }
        if (cfg.convert.equals("false")) {
            return false;
        }
        try {
            return engine.getClass().getMethod("getStoragePolicyJob").invoke(engine) == null;
        } catch (ReflectiveOperationException e) {
            return true; // stock QuestDB: no job
        }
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

    private String manifestKey(String table) {
        return cfg.prefix + table + "/_qdb/manifest.json";
    }

    private Set<String> pins(String table) throws IOException {
        Object l = readState("pins.json").get(table);
        Set<String> s = new HashSet<>();
        if (l instanceof List<?> list) {
            for (Object o : list) {
                s.add(String.valueOf(o));
            }
        }
        return s;
    }

    private Set<String> failedKeys() throws IOException {
        return readState("failed.json").keySet();
    }

    private void markFailed(String key, String why) throws IOException {
        Map<String, Object> m = readState("failed.json");
        m.put(key, why);
        writeState("failed.json", m);
    }

    private Map<String, Object> readState(String f) throws IOException {
        Path p = stateDir.resolve(f);
        return Files.exists(p) ? Json.obj(Files.readString(p)) : new LinkedHashMap<>();
    }

    private void writeState(String f, Map<String, Object> m) throws IOException {
        Path p = stateDir.resolve(f);
        Path tmp = stateDir.resolve(f + ".tmp");
        Files.writeString(tmp, Json.write(m));
        Files.move(tmp, p, StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
    }

    /** log once per (table, partition, action, object): states that persist across cycles */
    private void reportOnce(String table, String part, String action, String detail) {
        int sp = detail.indexOf(' ');
        String what = sp > 0 ? detail.substring(0, sp) : detail;
        if (reported.add(table + "|" + part + "|" + action + "|" + what)) {
            event(table, part, action, detail);
        }
    }

    private void event(String table, String part, String action, String detail) {
        LOG.info().$("tier ").$(action).$(" [table=").$(table).$(", partition=").$(part).$("] ").$(detail).$();
        if (!cfg.eventLog || sql == null) {
            return;
        }
        if (!Thread.currentThread().getName().equals("qdb-tier")) {
            exec.execute(() -> event(table, part, action, detail));
            return;
        }
        try {
            sql.exec("INSERT INTO " + LOG_TABLE + " VALUES (systimestamp(), " + Sql.lit(cfg.node) + ", " + (table == null ? "NULL" : Sql.lit(table))
                    + ", " + (part == null ? "NULL" : Sql.lit(part)) + ", " + Sql.lit(action) + ", " + Sql.lit(detail) + ")");
        } catch (Throwable t) {
            LOG.error().$("cannot log event: ").$(t.getMessage()).$();
        }
    }

    private static long nowMillis() {
        return System.currentTimeMillis();
    }

    private static long nowMicros() {
        return System.currentTimeMillis() * 1000;
    }

    // ===================================================================== manifest

    /** a table's manifest with the ETag it was read at */
    static final class Manifest {
        final Map<String, Map<String, Object>> parts = new TreeMap<>();
        final Map<String, Long> retired = new TreeMap<>();
        private final String key;
        private final String etag;

        private Manifest(String key, String etag) {
            this.key = key;
            this.etag = etag;
        }

        @SuppressWarnings("unchecked")
        static Manifest load(S3 s3, String key) throws IOException {
            S3.Response r = s3.get(key);
            Manifest m = new Manifest(key, r == null ? null : r.etag);
            if (r != null) {
                Map<String, Object> o = Json.obj(r.text());
                if (o.get("partitions") instanceof Map<?, ?> p) {
                    for (Map.Entry<?, ?> e : p.entrySet()) {
                        m.parts.put((String) e.getKey(), (Map<String, Object>) e.getValue());
                    }
                }
                if (o.get("retired") instanceof Map<?, ?> p) {
                    for (Map.Entry<?, ?> e : p.entrySet()) {
                        m.retired.put((String) e.getKey(), Json.num(e.getValue(), 0));
                    }
                }
            }
            return m;
        }

        void put(String part, Map<String, Object> entry, long now) {
            Map<String, Object> old = parts.put(part, entry);
            if (old != null && !Json.str(old.get("key"), "").equals(entry.get("key"))) {
                retired.put(Json.str(old.get("key"), ""), now);
            }
        }

        void retire(String part, long now) {
            Map<String, Object> old = parts.remove(part);
            if (old != null) {
                retired.put(Json.str(old.get("key"), ""), now);
            }
        }

        /** apply a change and write it conditionally; on a race reload and re-apply */
        Manifest update(S3 s3, Consumer<Manifest> change) throws IOException {
            Manifest cur = this;
            for (int attempt = 0; ; attempt++) {
                change.accept(cur);
                Map<String, Object> o = new LinkedHashMap<>();
                o.put("format", 1);
                o.put("partitions", cur.parts);
                o.put("retired", cur.retired);
                try {
                    s3.put(key, Json.write(o).getBytes(StandardCharsets.UTF_8), "application/json", cur.etag, cur.etag == null);
                    return load(s3, key);
                } catch (S3.S3Exception e) {
                    if ((e.status != 412 && e.status != 409) || attempt > 8) {
                        throw e;
                    }
                    cur = load(s3, key);
                }
            }
        }
    }
}
