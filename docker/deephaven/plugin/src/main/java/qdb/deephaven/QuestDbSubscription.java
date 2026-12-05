package qdb.deephaven;

import io.deephaven.chunk.WritableChunk;
import io.deephaven.chunk.attributes.Values;
import io.deephaven.engine.context.ExecutionContext;
import io.deephaven.engine.table.Table;
import io.deephaven.engine.table.TableDefinition;
import io.deephaven.engine.table.impl.sources.ArrayBackedColumnSource;
import io.deephaven.engine.updategraph.UpdateGraph;
import io.deephaven.io.logger.Logger;
import io.deephaven.internal.log.LoggerFactory;
import io.deephaven.stream.StreamChunkUtils;
import io.deephaven.stream.StreamConsumer;
import io.deephaven.stream.StreamPublisher;
import io.deephaven.stream.StreamToBlinkTableAdapter;
import io.questdb.client.cutlass.qwp.client.QwpColumnBatch;
import io.questdb.client.cutlass.qwp.client.QwpColumnBatchHandler;
import io.questdb.client.cutlass.qwp.client.QwpQueryClient;
import it.unimi.dsi.fastutil.longs.Long2IntOpenHashMap;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

/**
 * A QuestDB push subscription (qdb.pubsub plugin) as a Deephaven blink table.
 *
 * <pre>
 * QuestDB applies a txn -> plugin pushes a QWP RESULT_BATCH -> this thread copies it into
 * stream chunks -> consumer.accept -> updateGraph.requestRefresh() -> the next cycle starts at
 * once (not at the next 250 ms tick) and every listener downstream sees the rows.
 * </pre>
 *
 * Reconnects by itself: resubscribes {@code SINCE max(ts seen) - overlap} and drops re-sent
 * rows it already delivered (hash of all data columns), so the table neither stalls nor
 * repeats after a QuestDB restart.
 * <p>
 * Authentication: every (re)connect sends {@code Authorization: Bearer <token>}, read fresh from
 * {@link #token()} -- so a token file the portal rewrites before expiry keeps long-lived
 * subscriptions alive across reconnects.
 */
public final class QuestDbSubscription implements StreamPublisher, AutoCloseable {
    private static final Logger log = LoggerFactory.getLogger(QuestDbSubscription.class);
    private static final int CHUNK = ArrayBackedColumnSource.BLOCK_SIZE;
    private static final byte OP_SNAPSHOT = 3;

    private final String host;
    private final int port;
    private final String table;
    private final String initialQuery;
    private final String where; // "" or " WHERE <symbol column> IN (...)": kept on every resubscribe
    private final long overlapMicros;
    private final long minRefreshNanos;
    private final UpdateGraph updateGraph;
    private final Thread thread;
    private final CountDownLatch schemaReady = new CountDownLatch(1);
    private volatile boolean closed;
    private volatile QwpQueryClient client;
    private volatile Throwable startFailure;
    private static final int[] NOT_COMPATIBLE = QwpColumns.INCOMPATIBLE;
    private int[] colMap;   // our column index -> batch column index; null = identical layout
    private volatile boolean verifyShape = true; // check the next batch's shape (first batch of each connection)

    private List<QwpColumns.Col> cols;
    private TableDefinition definition;
    private int tsCol = -1;       // first Instant column (the designated timestamp leads in QuestDB order)
    private int opCol = -1;
    private int seqCol = -1;
    private StreamConsumer consumer;
    private StreamToBlinkTableAdapter adapter;

    // resume de-duplication
    private long maxTs = Long.MIN_VALUE;   // raw wire ticks
    private long ticksPerMicro = 1;  // 1 for TIMESTAMP (us), 1000 for TIMESTAMP_NS
    private final ArrayDeque<long[]> recent = new ArrayDeque<>(); // {ts, hash}
    private final Long2IntOpenHashMap recentCount = new Long2IntOpenHashMap();
    private boolean dedupActive;

    // stats
    public final AtomicLong rows = new AtomicLong();
    public final AtomicLong batches = new AtomicLong();
    public final AtomicLong resubscribes = new AtomicLong();
    public final AtomicLong skippedOnResume = new AtomicLong();
    /** streams cancelled because nothing arrived for {@link #stallMillis} (hub stuck, half-open socket) */
    public final AtomicLong stalls = new AtomicLong();
    /** the last stream end or connect failure (null after a batch arrives again) */
    public volatile String lastProblem;
    private volatile long lastActivityNanos = System.nanoTime();
    private volatile long lastBatchNanos = System.nanoTime();
    private final long stallMillis = Long.getLong("qdb.stall.seconds", 30L) * 1000L;
    private volatile int failures;
    private long lastRefresh;
    /** age of rows when they arrive from QuestDB (ns), before Deephaven: splits push vs engine latency */
    public final org.HdrHistogram.Histogram arrivalAge = new org.HdrHistogram.Histogram(60_000_000_000L, 3);

    private QuestDbSubscription(String host, int port, String table, String initialQuery, String where,
            long overlapMicros, long minRefreshNanos, UpdateGraph updateGraph) {
        this.where = where;
        this.host = host;
        this.port = port;
        this.table = table;
        this.initialQuery = initialQuery;
        this.overlapMicros = overlapMicros;
        this.minRefreshNanos = minRefreshNanos;
        this.updateGraph = updateGraph;
        this.thread = new Thread(this::run, "questdb-sub-" + table);
        this.thread.setDaemon(true);
        Thread w = new Thread(this::watchdog, "questdb-sub-watchdog-" + table);
        w.setDaemon(true);
        this.watchdog = w;
    }

    private final Thread watchdog;

    /** Milliseconds since the last pushed batch (any batch, also an empty one). */
    public long millisSinceLastBatch() {
        return (System.nanoTime() - lastBatchNanos) / 1_000_000L;
    }

    /**
     * Cancels a stream that has been silent for {@link #stallMillis}: the server stalled, the hub
     * is stuck or the socket is half open. The run loop then resubscribes (SINCE + dedup). Tables
     * that are legitimately quiet reconnect at that interval too, which is cheap and exact.
     */
    private void watchdog() {
        while (!closed) {
            sleepQuietly(Math.max(1000, Math.min(5000, stallMillis / 4)));
            QwpQueryClient c = client;
            if (closed || c == null || stallMillis <= 0) {
                continue;
            }
            long silent = (System.nanoTime() - lastActivityNanos) / 1_000_000L;
            if (silent > stallMillis) {
                stalls.incrementAndGet();
                lastProblem = "no data for " + silent + " ms";
                log.warn().append("questdb subscription to ").append(table).append(" silent for ").append(silent)
                        .append(" ms; reconnecting").endl();
                lastActivityNanos = System.nanoTime(); // one cancel per stall
                try {
                    c.cancel();
                } catch (Throwable ignored) {
                }
                try {
                    c.close();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    /**
     * @param snapshot "15m", "ALL", "SINCE <ticks>" or null (live only)
     * @param minRefreshMillis 0 = request a Deephaven cycle for every pushed batch (lowest
     *        latency); larger values cap the extra cycles (rows still arrive with the next cycle)
     */
    public static QuestDbSubscription start(String host, int port, String table, String snapshot,
            long minRefreshMillis) throws InterruptedException {
        return start(host, port, table, snapshot, minRefreshMillis, null);
    }

    /**
     * @param where null, or a row filter on a SYMBOL column: {@code "symbol IN ('BTC-USD','ETH-USD')"}
     *        (see {@link QuestDb#symbolFilter}); applied by QuestDB before rows are sent
     */
    public static QuestDbSubscription start(String host, int port, String table, String snapshot,
            long minRefreshMillis, String where) throws InterruptedException {
        String w = where == null || where.isBlank() ? "" : " WHERE " + where.trim();
        String q = "SUBSCRIBE " + table;
        if (snapshot != null && !snapshot.isEmpty()) {
            q += snapshot.regionMatches(true, 0, "SINCE", 0, 5) ? " " + snapshot : " SNAPSHOT " + snapshot;
        }
        q += w;
        QuestDbSubscription s = new QuestDbSubscription(host, port, table, q, w, 5_000_000L,
                TimeUnit.MILLISECONDS.toNanos(minRefreshMillis), ExecutionContext.getContext().getUpdateGraph());
        s.thread.start();
        s.watchdog.start();
        if (!s.schemaReady.await(30, TimeUnit.SECONDS)) {
            s.close();
            throw new IllegalStateException("no schema from " + host + ":" + port + " for " + table);
        }
        if (s.startFailure != null) {
            s.close();
            throw new IllegalStateException("subscribe failed: " + s.startFailure.getMessage(), s.startFailure);
        }
        s.adapter = new StreamToBlinkTableAdapter(s.definition, s, s.updateGraph, "questdb-" + table,
                Map.of(), true);
        return s;
    }

    public Table table() {
        return adapter.table();
    }

    // ---- StreamPublisher ----------------------------------------------------------------

    @Override
    public synchronized void register(StreamConsumer consumer) {
        this.consumer = consumer;
        notifyAll();
    }

    @Override
    public void flush() {
        // rows are handed over as they arrive (accept + requestRefresh); nothing buffered here
    }

    @Override
    public void shutdown() {
        close();
    }

    public String tableName() {
        return table;
    }

    public boolean isClosed() {
        return closed;
    }

    /** runs once when this subscription closes (the registry in {@link QuestDb} removes it) */
    void onClose(Runnable r) {
        onClose = r;
        if (closed) {
            r.run();
        }
    }

    private volatile Runnable onClose;

    @Override
    public void close() {
        closed = true;
        Runnable r = onClose;
        if (r != null) {
            onClose = null;
            r.run();
        }
        watchdog.interrupt();
        QwpQueryClient c = client;
        if (c != null) {
            try {
                c.cancel();
            } catch (Throwable ignored) {
            }
            try {
                c.close();
            } catch (Throwable ignored) {
            }
        }
        thread.interrupt();
    }

    // ---- stream thread --------------------------------------------------------------------

    private void run() {
        String query = initialQuery;
        while (!closed) {
            try (QwpQueryClient c = QwpQueryClient.newPlainText(host, port)) {
                client = c;
                String token = token();
                if (token != null) {
                    c.withBearerToken(token);
                }
                c.connect();
                verifyShape = true; // every (re)subscribe checks the schema on its first batch
                lastActivityNanos = System.nanoTime();
                final String q = query;
                final Throwable[] failure = new Throwable[1];
                c.execute(q, new QwpColumnBatchHandler() {
                    @Override
                    public void onBatch(QwpColumnBatch b) {
                        lastActivityNanos = lastBatchNanos = System.nanoTime();
                        lastProblem = null;
                        failures = 0;
                        try {
                            onPush(b);
                        } catch (Throwable t) {
                            failure[0] = t;
                            throw t;
                        }
                    }

                    @Override
                    public void onEnd(long totalRows) {
                    }

                    @Override
                    public void onError(byte status, String message) {
                        failure[0] = new IllegalStateException("QuestDB: " + message);
                    }
                });
                if (failure[0] != null && definition == null) {
                    startFailure = failure[0];
                    schemaReady.countDown();
                    return;
                }
                if (!closed) {
                    lastProblem = failure[0] == null ? "stream closed" : String.valueOf(failure[0].getMessage());
                    log.warn().append("questdb subscription ended for ").append(table).append(": ")
                            .append(lastProblem).endl();
                }
            } catch (Throwable t) {
                if (closed) {
                    return;
                }
                boolean authFailed = String.valueOf(t.getMessage()).contains("401");
                if (definition == null && schemaReady.getCount() > 0 && (authFailed || resubscribes.get() > 20)) {
                    if (authFailed) {
                        t = new IllegalStateException("QuestDB rejected the credentials (set QDB_TOKEN or QDB_TOKEN_FILE)", t);
                    }
                    startFailure = t;
                    schemaReady.countDown();
                    return;
                }
                lastProblem = String.valueOf(t);
                log.warn().append("questdb subscription error for ").append(table).append(": ").append(t).endl();
            } finally {
                client = null;
            }
            if (closed) {
                return;
            }
            resubscribes.incrementAndGet();
            final int n = ++failures;
            if (n >= 10 && (n & (n - 1)) == 0) { // 16, 32, ...: still failing, say so loudly
                log.error().append("questdb subscription to ").append(table).append(" cannot resume after ")
                        .append(n).append(" attempts (last: ").append(lastProblem).append("); still retrying").endl();
            }
            sleepQuietly(Math.min(10_000L, 1000L << Math.min(3, n - 1))); // 1, 2, 4, 8, 8 ... s
            lastActivityNanos = System.nanoTime();
            synchronized (this) {
                if (maxTs != Long.MIN_VALUE) {
                    // resume: re-send from shortly before the newest row we have, drop what we have
                    long since = maxTs - overlapMicros * ticksPerMicro;
                    query = "SUBSCRIBE " + table + " SINCE " + since + where;
                    dedupActive = true;
                } else {
                    query = initialQuery;
                }
            }
        }
    }

    private void onPush(QwpColumnBatch b) {
        if (definition == null) {
            cols = QwpColumns.of(b);
            definition = QwpColumns.definition(cols);
            for (int i = 0; i < cols.size(); i++) {
                String n = cols.get(i).name;
                if (tsCol < 0 && QwpColumns.isInstant(cols.get(i))) {
                    tsCol = i;
                    byte t = cols.get(i).wireType;
                    ticksPerMicro = t == io.questdb.client.cutlass.qwp.protocol.QwpConstants.TYPE_TIMESTAMP_NANOS ? 1000 : 1;
                }
                if (n.equals("qdb_op")) {
                    opCol = i;
                } else if (n.equals("qdb_seq_txn")) {
                    seqCol = i;
                }
            }
            schemaReady.countDown();
        } else if (verifyShape || b.getRowCount() == 0) {
            // First batch of every (re)subscribe, whatever its row count: the table may have been altered
            // while we were away. Columns are matched by name and type, so an added column is ignored
            // (the Deephaven table keeps its definition) and the rest keeps resuming exactly; a dropped
            // or retyped column cannot be served and fails loudly instead of misreading the batch.
            colMap = QwpColumns.map(cols, QwpColumns.of(b));
            if (colMap == NOT_COMPATIBLE) {
                colMap = null;
                throw new IllegalStateException("schema of " + table + " changed (a column was dropped or retyped); recreate the table");
            }
        }
        verifyShape = false;
        final int n = b.getRowCount();
        batches.incrementAndGet();
        if (n == 0) {
            return;
        }
        final StreamConsumer cons = awaitConsumer();
        if (cons == null) {
            return;
        }
        // rows to deliver (resume de-duplication only right after a reconnect)
        int[] keep = null;
        int kept = n;
        synchronized (this) {
            if (dedupActive) {
                keep = new int[n];
                kept = 0;
                boolean snapshotSeen = false;
                for (int r = 0; r < n; r++) {
                    boolean snap = opCol >= 0 && b.getByteValue(bc(opCol), r) == OP_SNAPSHOT;
                    snapshotSeen |= snap;
                    if (snap && recentCount.get(rowHash(b, r)) > 0) {
                        skippedOnResume.incrementAndGet();
                        continue;
                    }
                    keep[kept++] = r;
                }
                if (!snapshotSeen) {
                    dedupActive = false; // the re-sent snapshot is over
                }
            }
            if (tsCol >= 0) {
                remember(b, keep, kept);
            }
        }
        if (kept == 0) {
            return;
        }
        if (tsCol >= 0) {
            final long nowNs = io.deephaven.base.clock.Clock.system().currentTimeNanos();
            final long toNs = ticksPerMicro == 1000 ? 1 : 1000;
            synchronized (arrivalAge) {
                for (int i = 0; i < kept; i++) {
                    int r = keep == null ? i : keep[i];
                    if (!b.isNull(bc(tsCol), r) && opCol >= 0 && b.getByteValue(bc(opCol), r) != OP_SNAPSHOT) {
                        long age = nowNs - b.getLongValue(bc(tsCol), r) * toNs;
                        if (age >= 0 && age < 60_000_000_000L) {
                            arrivalAge.recordValue(age);
                        }
                    }
                }
            }
        }
        final List<WritableChunk<Values>[]> out = new ArrayList<>((kept + CHUNK - 1) / CHUNK);
        for (int lo = 0; lo < kept; lo += CHUNK) {
            final int len = Math.min(CHUNK, kept - lo);
            final WritableChunk<Values>[] chunks = StreamChunkUtils.makeChunksForDefinition(definition, len);
            for (int c = 0; c < cols.size(); c++) {
                chunks[c].setSize(len);
                if (keep == null) {
                    cols.get(c).fill(b, bc(c), lo, lo + len, chunks[c], 0);
                } else {
                    for (int i = 0; i < len; i++) {
                        int r = keep[lo + i];
                        cols.get(c).fill(b, bc(c), r, r + 1, chunks[c], i);
                    }
                }
            }
            out.add(chunks);
        }
        cons.accept(out);  // one cycle sees the whole batch
        rows.addAndGet(kept);
        final long now = System.nanoTime();
        if (minRefreshNanos == 0 || now - lastRefresh >= minRefreshNanos) {
            lastRefresh = now;
            updateGraph.requestRefresh();
        }
    }

    private int bc(int c) {
        return colMap == null ? c : colMap[c];
    }

    private synchronized StreamConsumer awaitConsumer() {
        long deadline = System.currentTimeMillis() + 30_000;
        while (consumer == null && !closed && System.currentTimeMillis() < deadline) {
            try {
                wait(100);
            } catch (InterruptedException e) {
                return null;
            }
        }
        return consumer;
    }

    private long rowHash(QwpColumnBatch b, int r) {
        long h = 0x9E3779B97F4A7C15L;
        for (int c = 0; c < cols.size(); c++) {
            if (c == opCol || c == seqCol) {
                continue;
            }
            h = (h ^ cols.get(c).hash(b, bc(c), r)) * 0xFF51AFD7ED558CCDL;
            h ^= h >>> 29;
        }
        return h;
    }

    /** keep hashes of delivered rows within the resume overlap of the newest timestamp */
    private void remember(QwpColumnBatch b, int[] keep, int kept) {
        final long window = 2 * overlapMicros * ticksPerMicro;
        for (int i = 0; i < kept; i++) {
            int r = keep == null ? i : keep[i];
            if (b.isNull(bc(tsCol), r)) {
                continue;
            }
            long ts = b.getLongValue(bc(tsCol), r);
            if (ts > maxTs) {
                maxTs = ts;
            }
            if (ts >= maxTs - window) {
                long h = rowHash(b, r);
                recent.addLast(new long[]{ts, h});
                recentCount.addTo(h, 1);
            }
        }
        while (!recent.isEmpty() && recent.peekFirst()[0] < maxTs - window) {
            long h = recent.pollFirst()[1];
            if (recentCount.addTo(h, -1) <= 1) {
                recentCount.remove(h);
            }
        }
    }

    /**
     * The bearer token for QuestDB, or null: system property {@code qdb.token.file} / env
     * {@code QDB_TOKEN_FILE} (re-read on every call), else {@code qdb.token} / {@code QDB_TOKEN}.
     */
    public static String token() {
        String file = prop("qdb.token.file", "QDB_TOKEN_FILE");
        if (file != null) {
            try {
                String t = java.nio.file.Files.readString(java.nio.file.Path.of(file)).trim();
                if (!t.isEmpty()) {
                    return t;
                }
            } catch (java.io.IOException e) {
                log.warn().append("cannot read token file ").append(file).append(": ").append(e.getMessage()).endl();
            }
        }
        return prop("qdb.token", "QDB_TOKEN");
    }

    private static String prop(String key, String env) {
        String v = System.getProperty(key);
        if (v == null || v.isBlank()) {
            v = System.getenv(env);
        }
        return v == null || v.isBlank() ? null : v.trim();
    }

    private static void sleepQuietly(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
    }

    public String arrivalReport() {
        synchronized (arrivalAge) {
            org.HdrHistogram.Histogram h = arrivalAge;
            return h.getTotalCount() == 0 ? "arrival: no rows" : String.format(
                    "arrival from QuestDB (ms): p50=%.2f p90=%.2f p99=%.2f p99.9=%.2f max=%.2f",
                    h.getValueAtPercentile(50) / 1e6, h.getValueAtPercentile(90) / 1e6, h.getValueAtPercentile(99) / 1e6,
                    h.getValueAtPercentile(99.9) / 1e6, h.getMaxValue() / 1e6);
        }
    }

    public void resetArrival() {
        synchronized (arrivalAge) {
            arrivalAge.reset();
        }
    }

    @Override
    public String toString() {
        return "QuestDbSubscription{" + table + ", rows=" + rows + ", batches=" + batches + ", resubscribes="
                + resubscribes + ", skippedOnResume=" + skippedOnResume + "}";
    }
}
