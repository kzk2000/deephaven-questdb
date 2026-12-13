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
import qdb.deephaven.common.PushStream;
import qdb.deephaven.common.QwpColumns;
import qdb.deephaven.common.ResumeDedup;

import java.io.IOException;
import java.util.ArrayList;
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

/**
 * A QuestDB table as a Deephaven TableDataService table, in Java (spike of phase 0).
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
 * Options ({@code Map}): history_seconds (600), settle_ms (0), hot_rows (200000), page_size (65536),
 * read_wait_ms (500), pool (3).
 */
public final class QuestDbTds implements TdsLocations.Source, AutoCloseable {
    private static final Logger log = LoggerFactory.getLogger(QuestDbTds.class);
    private static final Map<String, QuestDbTds> REGISTRY = new ConcurrentHashMap<>();
    private static final byte OP_SNAPSHOT = 3;
    private static final long SEC = 1_000_000_000L;

    private final String host, tableName, key;
    private final int httpPort, pubsubPort;
    private final long settleNs, historySeconds, waitNanos, hotRows;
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
    private LiveIndex index; // after install
    private final List<Object[]> pre = new ArrayList<>(); // batches received before the index exists
    private boolean installed;
    private volatile long publishedSize;
    private TdsLocations.Provider provider;
    private Table table;
    private PushStream stream;
    private ScheduledExecutorService timer;
    private final PageCache pages = new PageCache(8);

    // stats
    public final AtomicLong rowsPushed = new AtomicLong(), batchesPushed = new AtomicLong(),
            coldReads = new AtomicLong(), hotReads = new AtomicLong(), readWaitTimeouts = new AtomicLong(),
            skippedOnResume = new AtomicLong();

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
        this.waitNanos = num(o, "read_wait_ms", 500) * 1_000_000L;
        this.updateGraph = ExecutionContext.getContext().getUpdateGraph();
        this.clients = new QdbClients(host, httpPort, pubsubPort, (int) num(o, "pool", 3));
        this.schema = TdsSchema.read(host, httpPort, table);
    }

    private static long num(Map<String, Object> o, String k, long def) {
        Object v = o == null ? null : o.get(k);
        return v instanceof Number n ? n.longValue() : v == null ? def : Long.parseLong(v.toString());
    }

    // ---- entry points -----------------------------------------------------------------------

    public static Table live(String host, int httpPort, int pubsubPort, String table, Map<String, Object> opts) {
        String key = host + ":" + httpPort + ":" + pubsubPort + "/" + table;
        QuestDbTds t = REGISTRY.get(key);
        if (t != null && !t.closed) {
            return t.table;
        }
        synchronized (REGISTRY) {
            t = REGISTRY.get(key);
            if (t != null && !t.closed) {
                return t.table;
            }
            try {
                t = new QuestDbTds(host, httpPort, pubsubPort, table, opts, key);
                t.start();
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException(e);
            } catch (IOException e) {
                throw new IllegalStateException(e.getMessage(), e);
            }
            REGISTRY.put(key, t);
            return t.table;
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

    private void start() throws IOException, InterruptedException {
        long now = Clock.system().currentTimeNanos();
        long w0 = now - Math.floorMod(now, SEC) - SEC; // a settled second behind: nothing late straddles it
        long start = w0 - historySeconds * SEC;
        stream = new PushStream(host, pubsubPort, tableName, "SUBSCRIBE " + tableName + " SINCE " + w0, this::resumeQuery,
                new PushStream.Handler() {
                    @Override
                    public void onConnected() {
                        verifyShape = true;
                    }

                    @Override
                    public void onTableRecreated() {
                        // history counts, published positions and f0 belong to the old table
                        recreated = new LiveIndex.TableFailedException("table " + tableName
                                + " was dropped or recreated: re-create the live table");
                        log.error().append("questdb tds ").append(tableName).append(": ")
                                .append(recreated.getMessage()).endl();
                        REGISTRY.remove(key, QuestDbTds.this);
                        stream.close();
                    }

                    @Override
                    public void onBatch(QwpColumnBatch b) {
                        QuestDbTds.this.onPush(b);
                    }
                });
        stream.start(); // first batch (schema) seen
        LiveIndex.Config cfg;
        long f0;
        while (true) {
            long generation = stream.resubscribes.get();
            QdbClients.Histogram h = clients.histogram(tableName, start, w0, SEC);
            if (stream.resubscribes.get() == generation) {
                f0 = h.txn();
                HistoryIndex.Bounds bounds = HistoryIndex.fromBuckets(start, w0, h.starts(), h.counts());
                cfg = new LiveIndex.Config(layout.order, w0, f0, bounds);
                break;
            }
        }
        cfg.settleTicks = settleNs;
        cfg.hotBudgetRows = hotRows;
        cfg.alignTicks = 1000;
        provider = new TdsLocations.Provider(this);
        table = new PartitionAwareSourceTable(layout.definition, "questdb-tds-" + tableName,
                RegionedTableComponentFactoryImpl.INSTANCE, provider, updateGraph);
        long size;
        synchronized (lock) {
            index = new LiveIndex(cfg);
            for (Object[] p : pre) {
                index.push((ChunkBatch) p[0], now(), (Long) p[1]);
            }
            pre.clear();
            installed = true;
            size = index.size();
        }
        publishedSize = size;
        provider.location.publish(size);
        if (settleNs > 0) {
            timer = Executors.newSingleThreadScheduledExecutor(r -> {
                Thread t = new Thread(r, "qdb-tds-fold-" + tableName);
                t.setDaemon(true);
                return t;
            });
            timer.scheduleWithFixedDelay(this::foldTick, 2, 2, TimeUnit.MILLISECONDS);
        }
        log.info().append("questdb tds ").append(tableName).append(": ").append(size).append(" history rows from ")
                .append(start).append(" to ").append(w0).append(" at txn ").append(f0).endl();
    }

    private static long now() {
        return Clock.system().currentTimeNanos();
    }

    private String resumeQuery() {
        synchronized (dedup) {
            long since = dedup.beginResume();
            return since == Long.MIN_VALUE ? null : "SUBSCRIBE " + tableName + " SINCE " + since;
        }
    }

    // ---- receiving thread ---------------------------------------------------------------------

    private void onPush(QwpColumnBatch b) {
        if (recreated != null) {
            throw recreated;
        }
        final long recv = now();
        if (layout == null) {
            define(b);
            stream.markReady();
        }
        if (verifyShape || b.getRowCount() == 0) {
            bc = QwpColumns.map(cols, QwpColumns.of(b));
            if (bc == QwpColumns.INCOMPATIBLE) {
                bc = null;
                throw new IllegalStateException("schema of " + tableName + " changed (a column was dropped or retyped); recreate the table");
            }
            verifyShape = false;
        }
        final int n = b.getRowCount();
        if (n == 0) {
            return;
        }
        int[] keep = null;
        synchronized (dedup) {
            if (dedup.active()) {
                keep = dropResent(b, n);
            }
            remember(b, keep, keep == null ? n : keep.length);
        }
        ChunkBatch cb = build(b, n);
        if (keep != null) {
            if (keep.length == 0) {
                return;
            }
            cb = (ChunkBatch) cb.select(keep, keep.length);
        }
        rowsPushed.addAndGet(cb.n);
        batchesPushed.incrementAndGet();
        boolean grew;
        long size, first;
        synchronized (lock) {
            if (!installed) {
                pre.add(new Object[]{cb, recv});
                return;
            }
            first = publishedSize;
            grew = index.push(cb, now(), recv);
            size = index.size();
        }
        if (grew) {
            publish(size, first, recv);
        }
    }

    /** extends the location and starts a cycle, on the calling (receiving) thread */
    private void publish(long size, long first, long recv) {
        long slot = hops.stamp(first, size - first, recv);
        publishedSize = size;
        provider.location.publish(size);
        updateGraph.requestRefresh();
        hops.published(slot, now());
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
            throw new IllegalStateException("the TDS spike needs a TIMESTAMP_NS designated timestamp");
        }
        dedup.setTicksPerMicro(1000);
        layout = l;
    }

    private ChunkBatch build(QwpColumnBatch b, int n) {
        WritableChunk<Values>[] chunks = layout.newChunks(n);
        for (int c = 0; c < cols.size(); c++) {
            cols.get(c).fill(b, bc[c], 0, n, chunks[c], 0);
        }
        long[] ts = new long[n], seq = new long[n];
        byte[] op = new byte[n];
        var tsChunk = chunks[layout.tsCol].asLongChunk();
        for (int r = 0; r < n; r++) {
            ts[r] = tsChunk.get(r);
            op[r] = b.getByteValue(opCol, r);
            seq[r] = b.getLongValue(seqCol, r);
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

    private int[] dropResent(QwpColumnBatch b, int n) {
        int[] keep = new int[n];
        int kept = 0;
        boolean snapshotSeen = false;
        for (int r = 0; r < n; r++) {
            boolean snap = b.getByteValue(opCol, r) == OP_SNAPSHOT;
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
        return kept == n ? keep : java.util.Arrays.copyOf(keep, kept);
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
        Page page = pages.get(first, n, () -> loadPage(first, n));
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

    private Page loadPage(long first, int n) throws IOException, InterruptedException {
        if (recreated != null) {
            throw recreated;
        }
        final long[] target = {Long.MIN_VALUE};
        Page p = PageReader.read(lock, index, first, n, this::fetch, layout.order, () -> {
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
                index.recordRead(p);
            }
        } else {
            hotReads.incrementAndGet();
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

    private RowBatch fetch(long lo, long hi) throws IOException {
        StringBuilder sb = new StringBuilder("SELECT ");
        for (int i = 0; i < layout.names.length; i++) {
            sb.append(i == 0 ? "" : ",").append('"').append(layout.names[i].replace("\"", "\"\"")).append('"');
        }
        String ts = '"' + schema.tsColumn.replace("\"", "\"\"") + '"';
        sb.append(" FROM '").append(tableName.replace("'", "''")).append("' WHERE ").append(ts)
                .append(" >= cast(").append(lo).append(" as TIMESTAMP_NS) AND ").append(ts).append(" < cast(")
                .append(hi).append(" as TIMESTAMP_NS) ORDER BY ").append(ts);
        List<RowBatch> parts = new ArrayList<>();
        int[] ident = new int[cols.size()];
        for (int i = 0; i < ident.length; i++) {
            ident[i] = i;
        }
        clients.query(sb.toString(), b -> {
            int n = b.getRowCount();
            if (n == 0) {
                return;
            }
            WritableChunk<Values>[] chunks = layout.newChunks(n);
            for (int c = 0; c < cols.size(); c++) {
                cols.get(c).fill(b, c, 0, n, chunks[c], 0);
            }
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
        });
        if (parts.isEmpty()) {
            WritableChunk<Values>[] chunks = layout.newChunks(0);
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
