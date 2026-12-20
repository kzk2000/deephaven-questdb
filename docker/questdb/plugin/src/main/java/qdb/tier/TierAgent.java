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
import qdb.util.Json;

import java.io.Closeable;
import java.io.IOException;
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
    private final Lease lease;
    private final Gc gc;
    private final StateFiles state;
    private final TierSnapshots snapshots;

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
        this.lease = new Lease(cfg, s3, this::event);
        this.gc = new Gc(cfg, s3, lease, this::event);
        this.dbRoot = Path.of(engine.getConfiguration().getDbRoot()).toAbsolutePath();
        this.root = dbRoot.getParent();
        this.stateDir = root.resolve(".tier");
        this.backupDir = stateDir.resolve("backup");
        this.mount = Path.of(cfg.mount).toAbsolutePath();
        this.state = new StateFiles(stateDir);
        this.snapshots = new TierSnapshots(cfg, engine, s3, dbRoot, stateDir, state, () -> sql, this::localRefs, this::event);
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
        m.put("leader", lease.isLeader());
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
        return onAgent(snapshots::snapshot, 3600);
    }

    String rehydrate(String table, String part) throws Exception {
        return onAgent(() -> doRehydrate(table, part), 3600);
    }

    String release(String table, String part) throws Exception {
        return onAgent(() -> {
            Map<String, Object> pins = state.read("pins.json");
            Object l = pins.get(table);
            if (l instanceof List<?> list) {
                List<Object> nl = new ArrayList<>(list);
                nl.remove(part);
                pins.put(table, nl);
                state.write("pins.json", pins);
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
            lease.acquire();
        } catch (IOException e) {
            err = "lease: " + e.getMessage();
        }
        ObjHashSet<TableToken> tokens = new ObjHashSet<>();
        engine.getTableTokens(tokens, false);
        try {
            snapshots.syncPolicies(tokens);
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
        Set<String> refs = null;
        try {
            // a list that could not be read in full is never published: neither a heartbeat with a shorter
            // list nor a GC that trusts it; this cycle skips both and the next one tries again
            refs = localRefs();
            lease.heartbeat(refs);
            if (lease.stillLeader()) {
                gc.run();
            }
        } catch (IOException e) {
            err = "heartbeat/gc: " + e.getMessage();
            LOG.error().$("tier: heartbeat and GC skipped this cycle: ").$(e.getMessage()).$();
        }
        summary.put("node", cfg.node);
        summary.put("leader", lease.isLeader());
        summary.put("remoteObjectsInUse", refs == null ? -1 : refs.size());
        summary.put("tables", tables);
        lastSummary = summary;
        lastError = err;
        lastCycleAt = System.currentTimeMillis();
        lastCycleMillis = lastCycleAt - t0;
        return summary;
    }

    /** one table: leader work (convert, upload, drop), then adoption on every node */
    private Map<String, Object> table(TableToken tok, Policy p) throws Exception {
        Manifest man = Manifest.load(s3, Manifest.key(cfg, tok.getTableName()));
        if (p == null && man.parts.isEmpty()) {
            return null;
        }
        TableRun t = new TableRun(tok, p, man);
        String err = t.load();
        if (err != null) {
            return Map.of("error", err);
        }
        t.dropRemote();
        t.convertAndUpload();
        t.adoptManifest();
        return t.summary();
    }

    /**
     * One table in one cycle: what the stages share (the manifest, the local partitions, the policy,
     * the reference time) and what they counted. The stages run in this order: {@link #dropRemote},
     * {@link #convertAndUpload}, {@link #adoptManifest}; the last one calls {@link #adopt},
     * {@link #finish} (verify) and {@link #rollback}.
     */
    private final class TableRun {
        final TableToken tok;
        final String name;
        final Policy p;
        Manifest man;
        final Path tableDir;
        Set<String> pins;
        final Map<String, Map<String, Object>> local = new LinkedHashMap<>();
        String partitionBy;
        long ref;
        boolean active;
        int uploaded, adopted, remote, dropped, converted, waiting, diverged, failed;

        TableRun(TableToken tok, Policy p, Manifest man) {
            this.tok = tok;
            this.name = tok.getTableName();
            this.p = p;
            this.man = man;
            this.tableDir = dbRoot.resolve(tok.getDirName());
        }

        /** reads the partitions; @return an error text when the table cannot be tiered, else null */
        String load() throws Exception {
            pins = pins(name);
            List<Map<String, Object>> parts = sql.rows("SELECT name, partitionBy, numRows, active, isParquet, maxTimestamp FROM table_partitions("
                    + Sql.lit(name) + ") WHERE attached");
            long newest = Long.MIN_VALUE;
            for (Map<String, Object> r : parts) {
                local.put((String) r.get("name"), r);
                partitionBy = (String) r.get("partitionBy");
                newest = Math.max(newest, Json.num(r.get("maxTimestamp"), Long.MIN_VALUE));
            }
            // stages are due relative to the newest row, capped at the wall clock (QuestDB's TTL rule)
            ref = newest == Long.MIN_VALUE ? nowMicros() : Math.min(newest, nowMicros());
            active = p != null && p.enabled;
            if (partitionBy == null) {
                partitionBy = sql.rows("SELECT partitionBy FROM tables() WHERE table_name = " + Sql.lit(name)).get(0).get("partitionBy").toString();
            }
            return partitionBy.equals("NONE") ? "table is not partitioned" : null;
        }

        /** DROP REMOTE: every node drops locally; the leader retires the objects */
        void dropRemote() throws Exception {
            if (!(active && p.dropRemote != 0)) {
                return;
            }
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
                if (man.parts.containsKey(part) && lease.stillLeader()) {
                    man = man.update(s3, m -> m.retire(part, nowMillis()));
                }
            }
        }

        /** leader: convert due partitions to Parquet and upload the sealed ones */
        void convertAndUpload() throws Exception {
            if (!(lease.isLeader() && active && p.hasRemote())) {
                return;
            }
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
                        continue; // the bucket already has these rows; adopt below
                    }
                }
                long[] d = digest(name, range, null);
                if (!lease.stillLeader()) {
                    return;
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
                if (!lease.stillLeader()) {
                    return; // uploaded but not published: an orphan, retired by the next leader's GC
                }
                man = man.update(s3, m -> m.put(part, ne, nowMillis()));
                uploaded++;
                event(name, part, "upload", key + " rows=" + d[0] + " bytes=" + size);
            }
        }

        /** every node: adopt the manifest */
        void adoptManifest() throws Exception {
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
        }

        Map<String, Object> summary() {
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
        Map<String, Object> all = state.read("pending.json");
        Map<String, Object> e = new LinkedHashMap<>();
        e.put("backup", backup == null ? "" : backup.toString());
        e.put("parquet", parquet);
        all.put(tok.getDirName() + "/" + part, e);
        state.write("pending.json", all);
        return e;
    }

    @SuppressWarnings("unchecked")
    private Map<String, Object> pending(TableToken tok, String part) throws IOException {
        return state.read("pending.json").get(tok.getDirName() + "/" + part) instanceof Map<?, ?> m ? (Map<String, Object>) m : null;
    }

    private void clearPending(TableToken tok, String part) throws IOException {
        Map<String, Object> all = state.read("pending.json");
        if (all.remove(tok.getDirName() + "/" + part) != null) {
            state.write("pending.json", all);
        }
    }

    /**
     * startup: a crash in the middle of a rollback can leave a partition detached with its copy in
     * the backup; put it back. Everything else pending is finished by the next cycle.
     */
    @SuppressWarnings("unchecked")
    private void recover() {
        try {
            Map<String, Object> all = state.read("pending.json");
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
        Map<String, Object> pins = state.read("pins.json");
        List<Object> l = pins.get(table) instanceof List<?> x ? new ArrayList<>(x) : new ArrayList<>();
        if (!l.contains(part)) {
            l.add(part);
        }
        pins.put(table, l);
        state.write("pins.json", pins);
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
     * startup: every object this node's partitions read must still be in the bucket. One can be gone
     * when the node was away longer than QDB_TIER_NODE_TIMEOUT_SECONDS (GC no longer waited for it):
     * queries on that partition then fail with an error, and the node should be re-bootstrapped.
     */
    private void checkRefs() {
        List<String> missing = new ArrayList<>();
        final Set<String> refs;
        try {
            refs = localRefs();
        } catch (IOException e) {
            LOG.error().$("cannot list the objects this node reads: ").$(e.getMessage()).$();
            return;
        }
        for (String k : refs) {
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

    /**
     * keys (relative to the prefix) this node's partitions read through the mount; an I/O error (other than a
     * partition that vanished while listing) is thrown, never turned into a shorter list
     */
    private Set<String> localRefs() throws IOException {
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
                } catch (NoSuchFileException gone) {
                    // the table or partition was dropped while listing: it references nothing any more
                }
            }
        } catch (NoSuchFileException gone) {
            // no database directory: nothing is read from the bucket
        }
        // backups and pins are local files; nothing else references the bucket
        return refs;
    }

    // ===================================================================== snapshots

    // ===================================================================== policies, state, log

    static boolean eligible(TableToken tok) {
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

    private Set<String> pins(String table) throws IOException {
        Object l = state.read("pins.json").get(table);
        Set<String> s = new HashSet<>();
        if (l instanceof List<?> list) {
            for (Object o : list) {
                s.add(String.valueOf(o));
            }
        }
        return s;
    }

    private Set<String> failedKeys() throws IOException {
        return state.read("failed.json").keySet();
    }

    private void markFailed(String key, String why) throws IOException {
        Map<String, Object> m = state.read("failed.json");
        m.put(key, why);
        state.write("failed.json", m);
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

    static long nowMillis() {
        return System.currentTimeMillis();
    }

    static long nowMicros() {
        return System.currentTimeMillis() * 1000;
    }
}
