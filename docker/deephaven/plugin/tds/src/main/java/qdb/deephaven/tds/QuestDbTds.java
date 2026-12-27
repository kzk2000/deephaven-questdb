package qdb.deephaven.tds;

import io.deephaven.base.clock.Clock;
import io.deephaven.chunk.WritableChunk;
import io.deephaven.chunk.attributes.Values;
import io.deephaven.engine.context.ExecutionContext;
import io.deephaven.engine.table.Table;
import io.deephaven.engine.table.impl.PartitionAwareSourceTable;
import io.deephaven.engine.table.impl.sources.regioned.RegionedTableComponentFactoryImpl;
import io.deephaven.engine.updategraph.UpdateGraph;
import io.deephaven.internal.log.LoggerFactory;
import io.deephaven.io.logger.Logger;
import io.questdb.client.cutlass.qwp.client.QwpColumnBatch;
import io.questdb.client.cutlass.qwp.protocol.QwpConstants;
import qdb.deephaven.common.ProgressMarkers;
import qdb.deephaven.common.QdbToken;
import qdb.deephaven.common.PushStream;
import qdb.deephaven.common.QwpColumns;
import qdb.deephaven.common.ResumeDedup;
import qdb.deephaven.common.SqlText;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;
import java.util.stream.IntStream;

/**
 * A QuestDB table as a Deephaven TableDataService table, in Java.
 *
 * <pre>
 * t = QuestDbTds.live("questdb", 9000, 9010, "trades", Map.of("history_seconds", 600))   // Groovy / Java
 * </pre>
 *
 * Rows below the start watermark W0 are history, counted once with {@code HISTOGRAM} (exact, pinned to one
 * WAL txn) and paged from QuestDB with range queries. Rows from {@code SUBSCRIBE t SINCE W0} are handed to a
 * {@link LiveIndex} ON THE RECEIVING THREAD; when it grew, the location is extended and
 * {@code UpdateGraph.requestRefresh()} runs on the same thread (no executor hop, no timer, settle 0 by default).
 * Cold pages are read with {@link PageReader} (applied txn after the fetch, wait for the stream, refit).
 *
 * Options ({@code Map}): history_seconds (600; negative = the whole table), settle_ms (0), hot_rows (200000),
 * page_size (65536), read_wait_ms (500, or 5000 with progress markers), pool (3), symbols (a collection or array of
 * values: {@code SUBSCRIBE ... WHERE <symbol_column> IN (...)}, the same filter on history counts, key load and
 * page queries), symbol_column ("symbol"), progress (true: {@code SUBSCRIBE ... PROGRESS}; an older plugin is a startup error), progress_ms (100), key_store (true; used only for tables with DEDUP keys),
 * key_horizon_seconds (21600), max_late_rows (1000000), safety_net (true), settle_cap_ms (2000),
 * safety_late_rows (100 per 10 s), stream_watermark (true: W never passes the newest pushed timestamp + 1, see
 * {@link LiveIndex.Config#streamWatermark}; false = W from the clock alone, only for comparisons),
 * column_fetch (false; true: a cold page reads only the columns asked for, see {@link ColumnPages}).
 *
 * <p>Start order (the invariant {@link HistoryIndex.Counter} documents): SUBSCRIBE first (its seqTxn T0), then
 * the history key load (state S1 &gt;= T0), then HISTOGRAM (f0 &gt;= S1). Every row committed after T0 is pushed,
 * so the key store holds every key that existed before any later upsert, and rows below w0 committed up to f0
 * are dropped as counted.
 */
public final class QuestDbTds implements TdsLocations.Source, AutoCloseable {
    private static final Logger log = LoggerFactory.getLogger(QuestDbTds.class);
    private static final Map<String, QuestDbTds> REGISTRY = new ConcurrentHashMap<>();
    /** one lock per registry key: a start that hangs (schema read, SUBSCRIBE) holds up only calls for the same table */
    private static final Map<String, Object> STARTING = new ConcurrentHashMap<>();
    private static final byte OP_SNAPSHOT = 3;
    private static final long SEC = 1_000_000_000L;

    private static final long HOUR = 3600 * SEC;
    private static final String PLUGIN_TOO_OLD = "the QuestDB pub/sub plugin (qdb.pubsub) is too old: this Deephaven "
            + "image needs the one built from docker/questdb/plugin with HISTOGRAM ... WHERE and SUBSCRIBE ... "
            + "PROGRESS (rebuild and redeploy the questdb image together with the Deephaven image)";

    private final String host, tableName, key;
    private final int httpPort, pubsubPort;
    private final long settleNs, historySeconds, waitNanos, hotRows;
    private final String where; // null or the symbol filter ("sym" IN ('a', ...)), on every query
    private volatile boolean progress;
    private final long progressMs, keyHorizonNs, maxLateRows, settleCapNs, safetyLateRows;
    private final boolean streamWatermark;
    private final boolean useKeyStore, safetyNet;
    private int opB = -1, seqB = -1; // qdb_op / qdb_seq_txn in the current connection's batches
    private long preProgress = -1; // before install: highest PROGRESS marker txn
    private final int pageSize;
    private final UpdateGraph updateGraph;
    private final QdbClients clients;
    private final TdsSchema schema;
    private final Object lock = new Object(); // guards `index`; held by the stream thread around push / fold
    private final TdsHops hops = new TdsHops();
    private final ResumeDedup dedup = new ResumeDedup(5_000_000L);

    private Layout layout;
    private List<QwpColumns.Col> cols;
    private int[] bc; // our column -> batch column
    private int opCol = -1, seqCol = -1;
    private volatile boolean verifyShape = true;
    /** the first page with rows QuestDB no longer has logs one WARN */
    private volatile boolean missingWarned;
    private LiveIndex index; // after install
    private final PreBuffer pre; // batches received before the index exists (bounded)
    private boolean installed;
    private volatile long publishedSize;
    private TdsLocations.Provider provider;
    private Table table;
    private PushStream stream;
    private ScheduledExecutorService timer;
    private static final int CACHED_PAGES = 8; // of whole rows
    private final boolean columnFetch;
    private final PageCache pages = new PageCache(CACHED_PAGES);
    private ColumnPages columnPages; // column_fetch only

    // stats
    public final AtomicLong rowsPushed = new AtomicLong(), batchesPushed = new AtomicLong(),
            coldReads = new AtomicLong(), hotReads = new AtomicLong(), readWaitTimeouts = new AtomicLong(),
            skippedOnResume = new AtomicLong(), markers = new AtomicLong();
    /** cold page queries: how many, rows x columns, nanoseconds in total and in our copy into chunks */
    public final AtomicLong fetches = new AtomicLong(), fetchedCells = new AtomicLong(), fetchNanos = new AtomicLong(),
            fillNanos = new AtomicLong();

    private QuestDbTds(String host, int httpPort, int pubsubPort, String table, Map<String, Object> o, String key)
            throws IOException, InterruptedException {
        this.host = host;
        this.httpPort = httpPort;
        this.pubsubPort = pubsubPort;
        this.tableName = table;
        this.key = key;
        this.historySeconds = num(o, "history_seconds", 600);
        this.settleNs = num(o, "settle_ms", 0) * 1_000_000L;
        this.hotRows = num(o, "hot_rows", 200_000);
        this.pageSize = (int) num(o, "page_size", 65536);
        this.progress = bool(o, "progress", true);
        this.progressMs = num(o, "progress_ms", 100);
        this.waitNanos = num(o, "read_wait_ms", progress ? 5000 : 500) * 1_000_000L;
        this.where = symbolFilter(str(o, "symbol_column", "symbol"), o == null ? null : o.get("symbols"));
        this.useKeyStore = bool(o, "key_store", true);
        this.keyHorizonNs = num(o, "key_horizon_seconds", 6 * 3600) * SEC;
        this.maxLateRows = num(o, "max_late_rows", 1_000_000);
        this.safetyNet = bool(o, "safety_net", true);
        this.settleCapNs = num(o, "settle_cap_ms", 2000) * 1_000_000L;
        this.safetyLateRows = num(o, "safety_late_rows", 100);
        this.streamWatermark = bool(o, "stream_watermark", true);
        this.columnFetch = bool(o, "column_fetch", false);
        this.pre = new PreBuffer(num(o, "pre_max_rows", PreBuffer.DEFAULT_MAX_ROWS));
        this.updateGraph = ExecutionContext.getContext().getUpdateGraph();
        this.clients = new QdbClients(host, httpPort, pubsubPort, (int) num(o, "pool", 3));
        this.schema = TdsSchema.read(host, httpPort, table, QdbToken.get());
    }

    private static boolean bool(Map<String, Object> o, String k, boolean def) {
        Object v = o == null ? null : o.get(k);
        return v == null ? def : v instanceof Boolean b ? b : Boolean.parseBoolean(v.toString());
    }

    private static String str(Map<String, Object> o, String k, String def) {
        Object v = o == null ? null : o.get(k);
        return v == null ? def : v.toString();
    }

    /** {@code "col" IN ('a','b')}, or null for no values */
    static String symbolFilter(String column, Object values) {
        List<String> vals = new ArrayList<>();
        if (values instanceof Collection<?> c) {
            c.forEach(v -> vals.add(String.valueOf(v)));
        } else if (values instanceof Object[] a) {
            for (Object v : a) {
                vals.add(String.valueOf(v));
            }
        } else if (values != null) {
            for (String v : values.toString().split(",")) {
                if (!v.isBlank()) {
                    vals.add(v.trim());
                }
            }
        }
        if (vals.isEmpty()) {
            return null;
        }
        return SqlText.symbolFilter(column, vals);
    }

    private static long num(Map<String, Object> o, String k, long def) {
        Object v = o == null ? null : o.get(k);
        return v instanceof Number n ? n.longValue() : v == null ? def : Long.parseLong(v.toString());
    }

    // ---- entry points -----------------------------------------------------------------------

    public static Table live(String host, int httpPort, int pubsubPort, String table, Map<String, Object> opts) {
        return open(host, httpPort, pubsubPort, table, opts).table;
    }

    /** the running instance for (host, ports, table, symbol filter), started on first use (stats, hops) */
    public static QuestDbTds open(String host, int httpPort, int pubsubPort, String table, Map<String, Object> opts) {
        String key = host + ":" + httpPort + ":" + pubsubPort + "/" + table + "/"
                + symbolFilter(str(opts, "symbol_column", "symbol"), opts == null ? null : opts.get("symbols"))
                + "/" + OptionsKey.of(opts);
        QuestDbTds t = REGISTRY.get(key);
        if (t != null && !t.closed) {
            return t;
        }
        synchronized (STARTING.computeIfAbsent(key, k -> new Object())) {
            t = REGISTRY.get(key);
            if (t != null && !t.closed) {
                return t;
            }
            try {
                t = new QuestDbTds(host, httpPort, pubsubPort, table, opts, key);
                try {
                    t.start();
                } catch (Throwable e) {
                    t.close(); // the stream may be running already: stop its threads, release `pre` and the pool
                    throw e;
                }
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException(e);
            } catch (IOException e) {
                throw new IllegalStateException(e.getMessage(), e);
            }
            REGISTRY.put(key, t);
            if (t.closed) { // the stream failed for good at the very end of the start
                t.close(); // again: the registry entry and the timer came after the first one
                throw t.recreated != null ? t.recreated : new IllegalStateException("live table " + table + " closed while starting");
            }
            return t;
        }
    }

    public static Table live(String host, int httpPort, int pubsubPort, String table) {
        return live(host, httpPort, pubsubPort, table, null);
    }

    /** the running instance behind a table name (stats, hops) */
    public static QuestDbTds of(String table) {
        for (QuestDbTds t : REGISTRY.values()) {
            if (t.tableName.equals(table) && !t.closed) {
                return t;
            }
        }
        return null;
    }

    /** fails and releases the instances behind a table name (a notebook's way to drop one); returns how many */
    public static int closeTable(String table) {
        int n = 0;
        for (QuestDbTds t : new ArrayList<>(REGISTRY.values())) {
            if (t.tableName.equals(table) && !t.closed) {
                t.failTable("live table " + table + " was closed: call tds_table again");
                n++;
            }
        }
        return n;
    }

    public static void closeAll() {
        for (QuestDbTds t : new ArrayList<>(REGISTRY.values())) {
            t.close();
        }
    }

    public Table table() {
        return table;
    }

    public TdsHops hops() {
        return hops;
    }

    /** attaches the per-hop listener to the TDS table */
    public TdsHops attachHops() {
        hops.attach(table, schema.tsColumn);
        return hops;
    }

    // ---- start: subscribe, count history, install ---------------------------------------------

    private volatile boolean closed;
    /** set when the table was dropped or recreated: every read and push fails with this */
    private volatile LiveIndex.TableFailedException recreated;

    /**
     * Ends this table for good: every later read and push throws {@code message}, the location tells its
     * listeners (the Deephaven table fails instead of freezing), then {@link #close} stops the stream, the fold
     * timer and the pool and drops the registry entry, so the next {@code open} starts a fresh table.
     */
    private void failTable(String message) {
        LiveIndex.TableFailedException e = new LiveIndex.TableFailedException(message);
        recreated = e;
        TdsLocations.Provider p = provider;
        if (p != null) {
            try {
                p.location.fail(e);
            } catch (Throwable t) {
                log.warn().append("questdb tds ").append(tableName).append(": cannot fail the table: ").append(t).endl();
            }
        }
        close();
    }

    private PushStream openStream(String query) {
        return new PushStream(host, pubsubPort, tableName, query, this::resumeQuery, new PushStream.Handler() {
            @Override
            public void onConnected() {
                verifyShape = true;
            }

            @Override
            public void onTableRecreated() {
                // history counts, published positions and f0 belong to the old table
                String msg = "table " + tableName + " was dropped or recreated: re-create the live table";
                log.error().append("questdb tds ").append(tableName).append(": ").append(msg).endl();
                failTable(msg); // the table fails in Deephaven; close() frees the timer and the pool
            }

            @Override
            public void onFatal(String message) {
                failTable(message);
            }

            @Override
            public void onBatch(QwpColumnBatch b) {
                QuestDbTds.this.onPush(b);
            }
        });
    }

    private String subscribeTail() {
        return (where == null ? "" : " WHERE " + where) + (progress ? ProgressMarkers.clause(progressMs) : "");
    }

    private void start() throws IOException, InterruptedException {
        long now = Clock.system().currentTimeNanos();
        long w0 = now - Math.floorMod(now, SEC) - SEC; // a settled second behind: nothing late straddles it
        long start = historySeconds < 0 ? 0 : w0 - historySeconds * SEC;
        // 1. SUBSCRIBE (before anything is counted or loaded)
        stream = openStream("SUBSCRIBE " + tableName + " SINCE " + w0 + subscribeTail());
        try {
            stream.start(); // first batch (schema) seen
        } catch (IllegalStateException e) {
            if (progress && QdbClients.isUnsupported(e)) {
                throw new IOException(PLUGIN_TOO_OLD + " (the SUBSCRIBE ... PROGRESS statement was refused)", e);
            }
            throw e;
        }
        // 2. history keys for late upserts (DEDUP tables), 3. history counts pinned to one txn
        KeyStore keys = null;
        if (useKeyStore && layout.hasUpsertKeys) {
            long kLo = Math.max(start, w0 - keyHorizonNs);
            keys = new KeyStore(keyHorizonNs, HOUR, kLo);
            loadKeys(keys, kLo, w0);
        }
        LiveIndex.Config cfg;
        long f0;
        while (true) {
            long generation = stream.resubscribes.get();
            HistoryIndex.Frozen fr = countHistory(start, w0);
            if (stream.resubscribes.get() == generation) {
                f0 = fr.f();
                cfg = new LiveIndex.Config(layout.order, w0, f0, fr.history());
                break;
            }
        }
        if (closed) { // failed (pre cap, schema change) or closed while counting
            throw recreated != null ? recreated : new IllegalStateException("live table " + tableName + " closed while starting");
        }
        cfg.settleTicks = settleNs;
        cfg.hotBudgetRows = hotRows;
        cfg.alignTicks = 1000;
        cfg.maxLateRows = maxLateRows;
        cfg.keys = keys;
        cfg.safetyNet = safetyNet;
        cfg.safetyMaxSettle = Math.max(settleCapNs, settleNs);
        cfg.safetyLateRows = safetyLateRows;
        cfg.streamWatermark = streamWatermark;
        final long cap = cfg.safetyMaxSettle;
        cfg.onSettleRaised = new LiveIndex.SettleListener() {
            @Override
            public void raised(long o, long nw, long late, long lag) {
                log.warn().append("questdb tds ").append(tableName).append(": ").append(late)
                        .append(" late rows in 10 s (largest lag ").append(lag / 1_000_000).append(" ms): settle raised ")
                        .append(o / 1_000_000).append(" -> ").append(nw / 1_000_000).append(" ms (cap ")
                        .append(cap / 1_000_000).append(" ms; lowered again after 60 s without late rows)").endl();
            }

            @Override
            public void lowered(long o, long nw) {
                log.info().append("questdb tds ").append(tableName).append(": no late rows for 60 s, settle lowered ")
                        .append(o / 1_000_000).append(" -> ").append(nw / 1_000_000).append(" ms").endl();
            }
        };
        if (columnFetch) {
            columnPages = new ColumnPages(cols.size(), CACHED_PAGES * cols.size(), QuestDbTds::onlyColumn);
        }
        provider = new TdsLocations.Provider(this);
        table = new PartitionAwareSourceTable(layout.definition, "questdb-tds-" + tableName,
                RegionedTableComponentFactoryImpl.INSTANCE, provider, updateGraph);
        long size;
        synchronized (lock) {
            index = new LiveIndex(cfg);
            for (Object[] p : pre.batches()) {
                index.push((ChunkBatch) p[0], now(), (Long) p[1]);
            }
            pre.clear();
            if (preProgress >= 0) {
                index.noteProgress(preProgress);
            }
            installed = true;
            size = index.size();
        }
        publishedSize = size;
        provider.location.publish(size);
        if (settleNs > 0 || safetyNet) { // the safety net can raise a settle of 0 later
            timer = Executors.newSingleThreadScheduledExecutor(r -> {
                Thread t = new Thread(r, "qdb-tds-fold-" + tableName);
                t.setDaemon(true);
                return t;
            });
            timer.scheduleWithFixedDelay(this::foldTick, 2, 2, TimeUnit.MILLISECONDS);
        }
        log.info().append("questdb tds ").append(tableName).append(where == null ? "" : " where " + where)
                .append(": ").append(size).append(" history rows from ").append(start).append(" to ").append(w0)
                .append(" at txn ").append(f0).append(" (pinned)")
                .append(", progress ").append(progress ? "on" : "off").append(", key store ")
                .append(keys == null ? "off" : keys.size() + " keys").endl();
    }

    /** HISTOGRAM pinned to one seqTxn (with a symbol filter: HISTOGRAM ... WHERE) */
    private HistoryIndex.Frozen countHistory(long start, long w0) throws IOException, InterruptedException {
        try {
            QdbClients.Histogram h = clients.histogram(tableName, start, w0, SEC, where);
            return HistoryIndex.fromPinnedBuckets(start, w0, h.starts(), h.counts(), h.txn());
        } catch (IOException e) {
            if (where != null && QdbClients.isUnsupported(e)) {
                throw new IOException(PLUGIN_TOO_OLD + " (HISTOGRAM ... WHERE was refused)", e);
            }
            throw e;
        }
    }

    /** keys of the history rows in [lo, w0) (after SUBSCRIBE, before HISTOGRAM: see the class comment) */
    private void loadKeys(KeyStore keys, long lo, long w0) throws IOException {
        if (lo >= w0) {
            return;
        }
        StringBuilder sb = new StringBuilder("SELECT ");
        int[] hc = layout.hashCols;
        for (int k = 0; k < hc.length; k++) {
            sb.append(k == 0 ? "" : ",").append(quote(layout.names[hc[k]]));
        }
        String ts = quote(schema.tsColumn);
        sb.append(" FROM ").append(SqlText.literal(tableName)).append(" WHERE ").append(ts).append(" >= cast(")
                .append(lo).append(" as TIMESTAMP_NS) AND ").append(ts).append(" < cast(").append(w0)
                .append(" as TIMESTAMP_NS)").append(where == null ? "" : " AND " + where);
        int tsInHash = -1;
        for (int k = 0; k < hc.length; k++) {
            if (hc[k] == layout.tsCol) {
                tsInHash = k;
            }
        }
        if (tsInHash < 0) {
            throw new IOException("DEDUP keys of " + tableName + " do not include the designated timestamp");
        }
        final int tk = tsInHash;
        long[] loaded = {0};
        clients.query(sb.toString(), b -> {
            int n = b.getRowCount();
            if (n == 0) {
                return;
            }
            WritableChunk<Values>[] ch = layout.newKeyChunks(n);
            for (int k = 0; k < hc.length; k++) {
                cols.get(hc[k]).fill(b, k, 0, n, ch[hc[k]], 0);
            }
            var tsc = ch[hc[tk]].asLongChunk();
            for (int r = 0; r < n; r++) {
                keys.add(tsc.get(r), layout.keyHash(ch, r));
            }
            loaded[0] += n;
        });
        log.info().append("questdb tds ").append(tableName).append(": key store loaded ").append(loaded[0])
                .append(" history keys (").append(keys.bytes() / 1_000_000).append(" MB)").endl();
    }

    private static String quote(String col) {
        return '"' + col.replace("\"", "\"\"") + '"';
    }

    private static long now() {
        return Clock.system().currentTimeNanos();
    }

    private String resumeQuery() {
        synchronized (dedup) {
            long since = dedup.beginResume();
            return since == Long.MIN_VALUE ? null : "SUBSCRIBE " + tableName + " SINCE " + since + subscribeTail();
        }
    }

    // ---- receiving thread ---------------------------------------------------------------------

    private void onPush(QwpColumnBatch b) {
        if (recreated != null) {
            throw recreated;
        }
        if (closed) {
            return; // a failed or closed start: nothing may be kept
        }
        final long recv = now();
        if (layout == null) {
            define(b);
            stream.markReady();
        }
        if (verifyShape || b.getRowCount() == 0) {
            List<QwpColumns.Col> theirs = QwpColumns.of(b);
            bc = QwpColumns.map(cols, theirs);
            if (bc == QwpColumns.INCOMPATIBLE) {
                bc = null;
                throw new qdb.deephaven.common.FatalStreamException("schema of " + tableName
                        + " changed (a column was dropped or retyped): re-create the live table");
            }
            for (int i = 0; i < theirs.size(); i++) { // an added column moves the stream columns
                String nm = theirs.get(i).name;
                if (nm.equals("qdb_op")) {
                    opB = i;
                } else if (nm.equals("qdb_seq_txn")) {
                    seqB = i;
                }
            }
            verifyShape = false;
        }
        final int n = b.getRowCount();
        if (n == 0) {
            return;
        }
        // PROGRESS markers first: every table column of a marker row is NULL, nothing below may read one
        long[] mk = {-1};
        int[] data = progress ? ProgressMarkers.dataRows(n, r -> b.getByteValue(opB, r), r -> b.getLongValue(seqB, r), mk) : null;
        final int nd = data == null ? n : data.length;
        if (mk[0] >= 0) {
            markers.incrementAndGet();
        }
        ChunkBatch cb = null;
        if (nd > 0) {
            int[] keep;
            synchronized (dedup) {
                keep = dedup.active() ? dropResent(b, data, nd) : data;
                remember(b, keep, keep == null ? n : keep.length);
            }
            int kept = keep == null ? n : keep.length;
            if (kept > 0) {
                cb = build(b, keep, kept);
            }
        }
        if (cb != null) {
            rowsPushed.addAndGet(cb.n);
            batchesPushed.incrementAndGet();
        }
        boolean grew = false;
        long size, first;
        synchronized (lock) {
            if (closed) {
                return;
            }
            if (!installed) {
                if (cb != null) {
                    try {
                        pre.add(cb, recv, cb.n);
                    } catch (IllegalStateException e) { // cap exceeded: no retry helps
                        throw new qdb.deephaven.common.FatalStreamException(e.getMessage());
                    }
                }
                if (mk[0] > preProgress) {
                    preProgress = mk[0];
                }
                return;
            }
            first = publishedSize;
            if (cb != null) {
                grew = index.push(cb, now(), recv);
            }
            if (mk[0] >= 0) {
                index.noteProgress(mk[0]); // after the rows before it: T covers them
            }
            size = index.size();
        }
        if (grew) {
            publish(size, first, recv);
        }
        if (probe != null && index.stats().unresolvedKeys() > 0) { // off the lock, on this thread
            try {
                LiveIndex.resolveUnknownKeys(lock, index, probe);
            } catch (IOException e) {
                log.warn().append("questdb tds ").append(tableName).append(": key probe: ").append(e).endl();
            }
        }
    }

    /**
     * Resolves late upserts that the key store cannot answer (only when no store is configured: with a store
     * they are decided inside push). Null by default; the hook stays for a table without a store.
     */
    private volatile KeyProbe probe;

    public void setKeyProbe(KeyProbe p) {
        probe = p;
    }

    /** extends the location and starts a cycle, on the calling (receiving) thread */
    private void publish(long size, long first, long recv) {
        long slot = hops.stamp(first, size - first, recv);
        raisePublished(size);
        provider.location.publish(size);
        updateGraph.requestRefresh();
        hops.published(slot, now());
    }

    /** the stream thread and the fold timer publish from sizes read under the lock but applied outside it: never move back */
    private synchronized void raisePublished(long size) {
        if (size > publishedSize) {
            publishedSize = size;
        }
    }

    private void foldTick() {
        try {
            boolean grew;
            long size, first;
            synchronized (lock) {
                if (!installed) {
                    return;
                }
                first = publishedSize;
                grew = index.fold(now());
                size = index.size();
            }
            if (grew) {
                publish(size, first, now());
            }
        } catch (Throwable t) {
            log.warn().append("tds fold: ").append(t).endl();
        }
    }

    private void define(QwpColumnBatch b) {
        List<QwpColumns.Col> all = QwpColumns.of(b);
        cols = new ArrayList<>();
        for (int i = 0; i < all.size(); i++) {
            String n = all.get(i).name;
            if (n.equals("qdb_op")) {
                opCol = i;
            } else if (n.equals("qdb_seq_txn")) {
                seqCol = i;
            } else {
                cols.add(all.get(i));
            }
        }
        Layout l = new Layout(cols, schema);
        if (cols.get(l.tsCol).wireType != QwpConstants.TYPE_TIMESTAMP_NANOS) {
            throw new IllegalStateException("the TDS needs a TIMESTAMP_NS designated timestamp");
        }
        dedup.setTicksPerMicro(1000);
        layout = l;
    }

    /** rows {@code rows[0..n)} of the batch (null = 0..n-1) as a ChunkBatch, decoded run by run */
    private ChunkBatch build(QwpColumnBatch b, int[] rows, int n) {
        WritableChunk<Values>[] chunks = layout.newChunks(n);
        int[] runs = ProgressMarkers.runs(rows, n);
        for (int c = 0; c < cols.size(); c++) {
            int out = 0;
            for (int k = 0; k < runs.length; k += 2) {
                cols.get(c).fill(b, bc[c], runs[k], runs[k + 1], chunks[c], out);
                out += runs[k + 1] - runs[k];
            }
        }
        long[] ts = new long[n], seq = new long[n];
        byte[] op = new byte[n];
        var tsChunk = chunks[layout.tsCol].asLongChunk();
        for (int i = 0; i < n; i++) {
            int r = rows == null ? i : rows[i];
            ts[i] = tsChunk.get(i);
            op[i] = b.getByteValue(opB, r);
            seq[i] = b.getLongValue(seqB, r);
        }
        return new ChunkBatch(layout, chunks, ts, op, seq, 0, n);
    }

    // resume dedup (same scheme as the push tables: hash of every data column of re-sent snapshot rows)

    private long rowHash(QwpColumnBatch b, int r) {
        long h = 0x9E3779B97F4A7C15L;
        for (int c = 0; c < cols.size(); c++) {
            h = (h ^ cols.get(c).hash(b, bc[c], r)) * 0xFF51AFD7ED558CCDL;
            h ^= h >>> 29;
        }
        return h;
    }

    /** of {@code rows[0..n)} (null = 0..n-1), those not delivered before the resume; absolute row indices */
    private int[] dropResent(QwpColumnBatch b, int[] rows, int n) {
        int[] keep = new int[n];
        int kept = 0;
        boolean snapshotSeen = false;
        for (int i = 0; i < n; i++) {
            int r = rows == null ? i : rows[i];
            boolean snap = b.getByteValue(opB, r) == OP_SNAPSHOT;
            snapshotSeen |= snap;
            if (snap && dedup.seen(rowHash(b, r))) {
                skippedOnResume.incrementAndGet();
                continue;
            }
            keep[kept++] = r;
        }
        if (!snapshotSeen) {
            dedup.finish();
        }
        return java.util.Arrays.copyOf(keep, kept);
    }

    private void remember(QwpColumnBatch b, int[] keep, int kept) {
        for (int i = 0; i < kept; i++) {
            int r = keep == null ? i : keep[i];
            int tc = bc[layout.tsCol];
            if (b.isNull(tc, r)) {
                continue;
            }
            long ts = b.getLongValue(tc, r);
            if (dedup.track(ts)) {
                dedup.add(ts, rowHash(b, r));
            }
        }
        dedup.expire();
    }

    // ---- TdsLocations.Source: DH page reads ----------------------------------------------------

    @Override
    public long size() {
        return publishedSize;
    }

    @Override
    public Layout layout() {
        return layout;
    }

    @Override
    public int pageSize() {
        return pageSize;
    }

    @Override
    public void read(long first, int col, WritableChunk<Values> dst) throws Exception {
        int n = (int) Math.min(dst.capacity(), publishedSize - first);
        if (n <= 0) {
            dst.setSize(0);
            return;
        }
        Page page = columnFetch ? columnPages.get(first, n, col, want -> loadPage(first, n, want.stream().toArray()))
                : pages.get(first, n, () -> loadPage(first, n, allColumns()));
        int pos = 0;
        for (Piece p : page.pieces()) {
            ChunkBatch b = (ChunkBatch) p.batch();
            if (p.idx() == null) {
                dst.copyFromChunk(b.chunks[col], b.base + p.off(), pos, p.n());
                pos += p.n();
            } else {
                for (int k = 0; k < p.n(); k++, pos++) {
                    int r = p.row(k);
                    if (r < 0) {
                        Cells.setNull(dst, pos);
                    } else {
                        dst.copyFromChunk(b.chunks[col], b.base + r, pos, 1);
                    }
                }
            }
        }
        dst.setSize(pos);
    }

    private int[] allColumns() {
        return IntStream.range(0, cols.size()).toArray();
    }

    /** the page with one column of its history rows (rows served from RAM stay as they are) */
    private static Page onlyColumn(Page p, int col) {
        List<Piece> out = new ArrayList<>(p.pieces().size());
        for (Piece x : p.pieces()) {
            out.add(x.fromHistory() ? new Piece(((ChunkBatch) x.batch()).only(col), x.idx(), x.off(), x.n(), true) : x);
        }
        return new Page(out, p.rows(), p.extra(), p.missing(), p.unattributed());
    }

    private Page loadPage(long first, int n, int[] want) throws IOException, InterruptedException {
        if (recreated != null) {
            throw recreated;
        }
        final long[] target = {Long.MIN_VALUE};
        Page p = PageReader.read(lock, index, first, n, (lo, hi) -> fetch(lo, hi, want), layout.order, () -> {
            long a = appliedTxn();
            target[0] = a;
            return a;
        }, waitNanos);
        if (target[0] != Long.MIN_VALUE) {
            coldReads.incrementAndGet();
            synchronized (lock) {
                if (index.maxSeq() < target[0]) {
                    readWaitTimeouts.incrementAndGet(); // the newest txns produced no pushed rows (no PROGRESS marker yet)
                }
                // PageReader.read already recorded the page's extra / missing counts
            }
        } else {
            hotReads.incrementAndGet();
        }
        if (p.missing() > 0 && !missingWarned) {
            missingWarned = true;
            log.warn().append("questdb tds ").append(tableName).append(": ").append(p.missing())
                    .append(" published rows are no longer in QuestDB (a TTL partition drop or a DELETE)")
                    .append("; they are served as null rows from now on (stats missing_rows): keep formulas")
                    .append(" null-safe (e.g. bids == null ? NULL_DOUBLE : bids[0][0]) and history_seconds")
                    .append(" below the table's TTL").endl();
        }
        return p;
    }

    private long appliedTxn() {
        try {
            return clients.appliedTxn(tableName);
        } catch (IOException e) {
            throw new IllegalStateException(e);
        }
    }

    /** rows [lo, hi) with the columns {@code want} and the designated timestamp */
    private RowBatch fetch(long lo, long hi, int[] want) throws IOException {
        final int[] sel = IntStream.concat(IntStream.of(want), IntStream.of(layout.tsCol)).distinct().sorted().toArray();
        final long t0 = System.nanoTime();
        StringBuilder sb = new StringBuilder("SELECT ");
        for (int i = 0; i < sel.length; i++) {
            sb.append(i == 0 ? "" : ",").append('"').append(layout.names[sel[i]].replace("\"", "\"\"")).append('"');
        }
        String ts = '"' + schema.tsColumn.replace("\"", "\"\"") + '"';
        sb.append(" FROM ").append(SqlText.literal(tableName)).append(" WHERE ").append(ts)
                .append(" >= cast(").append(lo).append(" as TIMESTAMP_NS) AND ").append(ts).append(" < cast(")
                .append(hi).append(" as TIMESTAMP_NS)").append(where == null ? "" : " AND " + where)
                .append(" ORDER BY ").append(ts);
        List<RowBatch> parts = new ArrayList<>();
        clients.query(sb.toString(), b -> {
            int n = b.getRowCount();
            if (n == 0) {
                return;
            }
            long f0 = System.nanoTime();
            WritableChunk<Values>[] chunks = layout.newChunks(n, sel);
            for (int i = 0; i < sel.length; i++) {
                cols.get(sel[i]).fill(b, i, 0, n, chunks[sel[i]], 0);
            }
            fetchedCells.addAndGet((long) n * sel.length);
            long[] tsa = new long[n];
            byte[] op = new byte[n];
            long[] seq = new long[n];
            var tc = chunks[layout.tsCol].asLongChunk();
            for (int r = 0; r < n; r++) {
                tsa[r] = tc.get(r);
                op[r] = (byte) Op.HISTORY;
                seq[r] = -1;
            }
            parts.add(new ChunkBatch(layout, chunks, tsa, op, seq, 0, n));
            fillNanos.addAndGet(System.nanoTime() - f0);
        });
        fetches.incrementAndGet();
        fetchNanos.addAndGet(System.nanoTime() - t0);
        if (parts.isEmpty()) {
            WritableChunk<Values>[] chunks = layout.newChunks(0, sel);
            return new ChunkBatch(layout, chunks, new long[0], new byte[0], new long[0], 0, 0);
        }
        return parts.size() == 1 ? parts.get(0) : parts.get(0).concat(parts);
    }

    // ---- misc -----------------------------------------------------------------------------------

    public String stats() {
        LiveIndex.Stats s;
        synchronized (lock) {
            s = installed ? index.stats() : null;
        }
        return "QuestDbTds{" + tableName + " published=" + publishedSize + " rowsPushed=" + rowsPushed
                + " batches=" + batchesPushed + " coldReads=" + coldReads + " hotReads=" + hotReads
                + " read_wait_timeouts=" + readWaitTimeouts + " skippedOnResume=" + skippedOnResume
                + " resubscribes=" + (stream == null ? 0 : stream.resubscribes.get()) + " index=" + s + "}";
    }

    /**
     * Per-table counters as JSON (Python: {@code qdb_live.tds_table(...).stats()}): size (published rows),
     * late_rows, unattributed (extra rows no exclusion explained), unresolved_keys, lag_ms (now minus the
     * watermark: how far behind real time the published rows are), ms_since_last_batch, settle_ms (current, after
     * safety-net raises), key store size, progress (caught-up txn from markers), read counters, failure.
     */
    public String statsJson() {
        LiveIndex.Stats s;
        String failure;
        synchronized (lock) {
            s = installed ? index.stats() : null;
            failure = installed && index.failure() != null ? index.failure().getMessage()
                    : recreated != null ? recreated.getMessage() : null;
        }
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("table", tableName);
        m.put("where", where);
        m.put("size", publishedSize);
        if (s != null) {
            m.put("late_rows", s.lateRows());
            m.put("unattributed", s.unattributedExtra());
            m.put("unresolved_keys", s.unresolvedKeys());
            m.put("extra_rows", s.extraRows());
            m.put("missing_rows", s.missingRows());
            m.put("lag_ms", (now() - s.watermark()) / 1e6);
            m.put("settle_ms", s.settle() / 1e6);
            m.put("settle_raises", s.settleRaises());
            m.put("settle_lowers", s.settleLowers());
            m.put("pending_rows", s.pendingRows());
            m.put("hot_rows", s.hotRows());
            m.put("segments", s.segments());
            m.put("key_store_keys", s.keyStoreKeys());
            m.put("key_store_mb", s.keyStoreBytes() / 1e6);
            m.put("keys_answered_locally", s.keysAnsweredLocally());
            m.put("progress_txn", s.progressTxn());
            m.put("max_seq", s.maxSeq());
        }
        m.put("ms_since_last_batch", stream == null ? -1 : stream.millisSinceLastBatch());
        m.put("progress", progress);
        m.put("markers", markers.get());
        m.put("rows_pushed", rowsPushed.get());
        m.put("batches", batchesPushed.get());
        m.put("cold_reads", coldReads.get());
        m.put("hot_reads", hotReads.get());
        m.put("read_wait_timeouts", readWaitTimeouts.get());
        m.put("column_fetch", columnFetch);
        m.put("cold_queries", fetches.get());
        m.put("cold_cells", fetchedCells.get());
        m.put("cold_query_ms", fetchNanos.get() / 1e6);
        m.put("cold_fill_ms", fillNanos.get() / 1e6);
        m.put("skipped_on_resume", skippedOnResume.get());
        m.put("resubscribes", stream == null ? 0 : stream.resubscribes.get());
        m.put("last_problem", stream == null ? null : stream.lastProblem());
        m.put("failure", failure);
        StringBuilder sb = new StringBuilder("{");
        for (Map.Entry<String, Object> e : m.entrySet()) {
            sb.append(sb.length() == 1 ? "" : ",").append('"').append(e.getKey()).append("\":");
            Object v = e.getValue();
            if (v == null) {
                sb.append("null");
            } else if (v instanceof Number || v instanceof Boolean) {
                sb.append(v instanceof Double d && (d.isNaN() || d.isInfinite()) ? "null" : v.toString());
            } else {
                sb.append('"').append(v.toString().replace("\\", "\\\\").replace("\"", "\\\"")
                        .replace("\n", "\\n")).append('"');
            }
        }
        return sb.append('}').toString();
    }

    @Override
    public void close() {
        closed = true;
        REGISTRY.remove(key, this);
        if (stream != null) {
            stream.close();
        }
        if (timer != null) {
            timer.shutdownNow();
        }
        synchronized (lock) { // a stream thread inside onPush holds it only briefly
            pre.clear();
        }
        clients.close();
    }

    /** single-flight LRU of assembled pages that contain history rows (hot-only pages are not kept) */
    private static final class PageCache {
        record K(long first, int n) {
        }

        private final int cap;
        private final LinkedHashMap<K, CompletableFuture<Page>> map;

        PageCache(int cap) {
            this.cap = cap;
            this.map = new LinkedHashMap<>(16, 0.75f, true) {
                @Override
                protected boolean removeEldestEntry(Map.Entry<K, CompletableFuture<Page>> e) {
                    return size() > PageCache.this.cap;
                }
            };
        }

        interface Loader {
            Page load() throws Exception;
        }

        Page get(long first, int n, Loader loader) throws Exception {
            K k = new K(first, n);
            CompletableFuture<Page> f;
            boolean mine = false;
            synchronized (this) {
                f = map.get(k);
                if (f == null) {
                    f = new CompletableFuture<>();
                    map.put(k, f);
                    mine = true;
                }
            }
            if (mine) {
                try {
                    Page p = loader.load();
                    f.complete(p);
                    if (p.pieces().stream().noneMatch(Piece::fromHistory)) {
                        synchronized (this) {
                            map.remove(k, f);
                        }
                    }
                } catch (Throwable t) {
                    f.completeExceptionally(t);
                    synchronized (this) {
                        map.remove(k, f);
                    }
                    throw t;
                }
            }
            try {
                return f.get();
            } catch (ExecutionException e) {
                if (e.getCause() instanceof Exception ex) {
                    throw ex;
                }
                throw e;
            }
        }
    }
}
