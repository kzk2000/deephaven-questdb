package qdb.deephaven;

import io.deephaven.base.clock.Clock;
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
import io.questdb.client.cutlass.qwp.protocol.QwpConstants;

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
 * {@link QdbToken#get()} -- so a token file the portal rewrites before expiry keeps long-lived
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
    private final long minRefreshNanos;
    private final UpdateGraph updateGraph;
    private final Thread thread;
    private final Thread watchdog;
    private final CountDownLatch schemaReady = new CountDownLatch(1);
    private volatile boolean closed;
    private volatile Runnable onClose;
    private volatile QwpQueryClient client;
    private volatile Throwable startFailure;
    private int[] colMap;   // our column index -> batch column index; null = identical layout
    private volatile boolean verifyShape = true; // check the next batch's shape (first batch of each connection)

    private List<QwpColumns.Col> cols;
    private TableDefinition definition;
    private int tsCol = -1;       // first Instant column (the designated timestamp leads in QuestDB order)
    private int opCol = -1;
    private int seqCol = -1;
    private StreamConsumer consumer;
    private StreamToBlinkTableAdapter adapter;

    private final ResumeDedup dedup; // guarded by its own monitor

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
    private final ArrivalLatency arrival = new ArrivalLatency();

    private QuestDbSubscription(String host, int port, String table, String initialQuery, String where,
            long overlapMicros, long minRefreshNanos, UpdateGraph updateGraph) {
        this.where = where;
        this.host = host;
        this.port = port;
        this.table = table;
        this.initialQuery = initialQuery;
        this.dedup = new ResumeDedup(overlapMicros);
        this.minRefreshNanos = minRefreshNanos;
        this.updateGraph = updateGraph;
        this.thread = new Thread(this::run, "questdb-sub-" + table);
        this.thread.setDaemon(true);
        this.watchdog = new Thread(this::watchdog, "questdb-sub-watchdog-" + table);
        this.watchdog.setDaemon(true);
    }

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
                abort(c);
            }
        }
    }

    /** ends a stream from outside its thread; the run loop notices and reconnects (or exits when closed) */
    private static void abort(QwpQueryClient c) {
        try {
            c.cancel();
        } catch (Throwable ignored) {
        }
        try {
            c.close();
        } catch (Throwable ignored) {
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
            abort(c);
        }
        thread.interrupt();
    }

    // ---- stream thread --------------------------------------------------------------------

    private void run() {
        String query = initialQuery;
        while (!closed) {
            try (QwpQueryClient c = QwpQueryClient.newPlainText(host, port)) {
                client = c;
                String token = QdbToken.get();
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
            synchronized (dedup) {
                // resume: re-send from shortly before the newest row we have, drop what we have
                long since = dedup.beginResume();
                query = since == Long.MIN_VALUE ? initialQuery : "SUBSCRIBE " + table + " SINCE " + since + where;
            }
        }
    }

    private void onPush(QwpColumnBatch b) {
        if (definition == null) {
            defineFrom(b);
        } else if (verifyShape || b.getRowCount() == 0) {
            matchSchema(b);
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
        int[] keep = null; // rows to deliver; null = all (resume filtering only right after a reconnect)
        int kept = n;
        synchronized (dedup) {
            if (dedup.active()) {
                keep = dropResent(b, n);
                kept = keep.length;
            }
            if (tsCol >= 0) {
                remember(b, keep, kept);
            }
        }
        if (kept == 0) {
            return;
        }
        if (tsCol >= 0) {
            recordArrival(b, keep, kept);
        }
        cons.accept(toChunks(b, keep, kept)); // one cycle sees the whole batch
        rows.addAndGet(kept);
        final long now = System.nanoTime();
        if (minRefreshNanos == 0 || now - lastRefresh >= minRefreshNanos) {
            lastRefresh = now;
            updateGraph.requestRefresh();
        }
    }

    /** first batch ever: the table definition and the special columns come from it */
    private void defineFrom(QwpColumnBatch b) {
        cols = QwpColumns.of(b);
        definition = QwpColumns.definition(cols);
        for (int i = 0; i < cols.size(); i++) {
            String n = cols.get(i).name;
            if (tsCol < 0 && QwpColumns.isInstant(cols.get(i))) {
                tsCol = i;
                dedup.setTicksPerMicro(cols.get(i).wireType == QwpConstants.TYPE_TIMESTAMP_NANOS ? 1000 : 1);
            }
            if (n.equals("qdb_op")) {
                opCol = i;
            } else if (n.equals("qdb_seq_txn")) {
                seqCol = i;
            }
        }
        schemaReady.countDown();
    }

    /**
     * First batch of every (re)subscribe, whatever its row count: the table may have been altered
     * while we were away. Columns are matched by name and type, so an added column is ignored
     * (the Deephaven table keeps its definition) and the rest keeps resuming exactly; a dropped
     * or retyped column cannot be served and fails loudly instead of misreading the batch.
     */
    private void matchSchema(QwpColumnBatch b) {
        colMap = QwpColumns.map(cols, QwpColumns.of(b));
        if (colMap == QwpColumns.INCOMPATIBLE) {
            colMap = null;
            throw new IllegalStateException("schema of " + table + " changed (a column was dropped or retyped); recreate the table");
        }
    }

    /** the rows of a resumed stream's snapshot that were not delivered before (see {@link ResumeDedup}) */
    private int[] dropResent(QwpColumnBatch b, int n) {
        final int[] keep = new int[n];
        int kept = 0;
        boolean snapshotSeen = false;
        for (int r = 0; r < n; r++) {
            boolean snap = opCol >= 0 && b.getByteValue(bc(opCol), r) == OP_SNAPSHOT;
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

    private void recordArrival(QwpColumnBatch b, int[] keep, int kept) {
        final long nowNs = Clock.system().currentTimeNanos();
        final long toNs = dedup.ticksPerMicro() == 1000 ? 1 : 1000;
        synchronized (arrival.lock()) {
            for (int i = 0; i < kept; i++) {
                int r = keep == null ? i : keep[i];
                if (!b.isNull(bc(tsCol), r) && opCol >= 0 && b.getByteValue(bc(opCol), r) != OP_SNAPSHOT) {
                    arrival.record(nowNs - b.getLongValue(bc(tsCol), r) * toNs);
                }
            }
        }
    }

    /** the delivered rows as stream chunks of at most {@link #CHUNK} rows */
    private List<WritableChunk<Values>[]> toChunks(QwpColumnBatch b, int[] keep, int kept) {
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
        return out;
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
        for (int i = 0; i < kept; i++) {
            int r = keep == null ? i : keep[i];
            if (b.isNull(bc(tsCol), r)) {
                continue;
            }
            long ts = b.getLongValue(bc(tsCol), r);
            if (dedup.track(ts)) {
                dedup.add(ts, rowHash(b, r));
            }
        }
        dedup.expire();
    }

    private static void sleepQuietly(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
    }

    public String arrivalReport() {
        return arrival.report();
    }

    public void resetArrival() {
        arrival.reset();
    }

    @Override
    public String toString() {
        return "QuestDbSubscription{" + table + ", rows=" + rows + ", batches=" + batches + ", resubscribes="
                + resubscribes + ", skippedOnResume=" + skippedOnResume + "}";
    }
}
