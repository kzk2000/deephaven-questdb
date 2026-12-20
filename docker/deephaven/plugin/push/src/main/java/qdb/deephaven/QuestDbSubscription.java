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
import io.questdb.client.cutlass.qwp.protocol.QwpConstants;
import qdb.deephaven.common.ArrivalLatency;
import qdb.deephaven.common.ProgressMarkers;
import qdb.deephaven.common.PushStream;
import qdb.deephaven.common.QwpColumns;
import qdb.deephaven.common.ResumeDedup;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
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
 * <p>
 * PROGRESS markers (opt-in, {@code -Dqdb.progress=true} or {@link #start(String, int, String, String, long,
 * String, boolean)}): {@code SUBSCRIBE ... PROGRESS}; marker rows ({@code qdb_op = 4}, every table column NULL)
 * are dropped before the table, the resume dedup and the SINCE bookkeeping, their txn is {@link #caughtUpTxn},
 * and (being batches) they keep the stall watchdog quiet on a quiet or filtered table. An older plugin that
 * rejects PROGRESS is retried without it.
 */
public final class QuestDbSubscription implements StreamPublisher, AutoCloseable {
    private static final Logger log = LoggerFactory.getLogger(QuestDbSubscription.class);
    private static final int CHUNK = ArrayBackedColumnSource.BLOCK_SIZE;
    private static final byte OP_SNAPSHOT = 3;

    private final String table;
    private final String initialQuery;
    private final String where; // "" or " WHERE <symbol column> IN (...)": kept on every resubscribe
    private final boolean progress;
    /** highest PROGRESS marker txn: every row of transactions up to it was delivered (-1 = none yet) */
    public volatile long caughtUpTxn = -1;
    public final AtomicLong markers = new AtomicLong();
    private final long minRefreshNanos;
    private final UpdateGraph updateGraph;
    private final PushStream stream;
    private volatile boolean closed;
    /** append-only tables fail instead of skipping rows when a resume is over the server's queue limit */
    private final boolean failOnGap;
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

    // stats (shared with the push stream)
    public final AtomicLong rows = new AtomicLong();
    public final AtomicLong batches;
    public final AtomicLong resubscribes;
    public final AtomicLong skippedOnResume = new AtomicLong();
    /** streams cancelled because nothing arrived for the stall time (hub stuck, half-open socket) */
    public final AtomicLong stalls;
    /** the last stream end or connect failure (null after a batch arrives again) */
    public volatile String lastProblem;
    private long lastRefresh;
    private final ArrivalLatency arrival = new ArrivalLatency();

    private QuestDbSubscription(String host, int port, String table, String initialQuery, String where,
            boolean progress, boolean failOnGap, long overlapMicros, long minRefreshNanos, UpdateGraph updateGraph) {
        this.failOnGap = failOnGap;
        this.where = where;
        this.progress = progress;
        this.table = table;
        this.initialQuery = initialQuery;
        this.dedup = new ResumeDedup(overlapMicros);
        this.minRefreshNanos = minRefreshNanos;
        this.updateGraph = updateGraph;
        this.stream = new PushStream(host, port, table, initialQuery, this::resumeQuery, new PushStream.Handler() {
            @Override
            public void onProblem(String problem) {
                lastProblem = problem;
            }

            @Override
            public void onTableRecreated() {
                // the table we resumed from no longer exists: forget the resume position and take the
                // original snapshot spec again. blink then shows the new table; ring / appendOnly keep
                // the rows of the old one (a Deephaven table cannot be cleared from here).
                synchronized (dedup) {
                    dedup.reset();
                }
                caughtUpTxn = -1; // a txn of the old table means nothing for the new one
                log.warn().append("questdb table ").append(table).append(" was dropped or recreated: resubscribing with ")
                        .append(initialQuery).endl();
                lastProblem = "table recreated: resubscribed with the original snapshot (ring / appendOnly tables"
                        + " still hold rows of the old table; close and recreate them)";
            }

            @Override
            public boolean onResumeTooLarge() {
                if (failOnGap) {
                    return false; // append-only: a hole in the history is not allowed; the stream fails the table
                }
                // blink / ring: more than pubsub.max.pending.rows rows were committed since the newest row we
                // have, so no resume can succeed. Forget the resume position and take the initial snapshot
                // again: the rows in between are skipped; a ring may hold some rows of the snapshot twice.
                synchronized (dedup) {
                    dedup.reset();
                }
                caughtUpTxn = -1;
                log.warn().append("questdb table ").append(table).append(": more than pubsub.max.pending.rows rows were"
                        + " committed since the last row received, so they cannot be resent and are skipped;"
                        + " resubscribing with ").append(initialQuery).endl();
                return true;
            }

            @Override
            public void onFatal(String message) {
                // a dropped / retyped column: the subscription is closed for good (the stream logged one ERROR);
                // re-create the table (QuestDb.blink / ring / appendOnly again) after fixing the source
                lastProblem = message;
                closed = true;
                // the table and everything derived from it fail in Deephaven: without this they would only stop
                // ticking, and stale rows look like live ones
                StreamConsumer c;
                synchronized (QuestDbSubscription.this) {
                    c = consumer;
                }
                if (c != null) {
                    c.acceptFailure(new IllegalStateException("questdb table " + table + ": " + message));
                }
            }

            @Override
            public void onConnected() {
                verifyShape = true; // every (re)subscribe checks the schema on its first batch
            }

            @Override
            public void onBatch(QwpColumnBatch b) {
                onPush(b);
            }
        });
        this.batches = stream.batches;
        this.resubscribes = stream.resubscribes;
        this.stalls = stream.stalls;
    }

    /** resume: re-send from shortly before the newest row we have, drop what we have; null = from the start */
    private String resumeQuery() {
        synchronized (dedup) {
            long since = dedup.beginResume();
            return since == Long.MIN_VALUE ? null : "SUBSCRIBE " + table + " SINCE " + since + where
                    + (progress ? ProgressMarkers.clause(0) : "");
        }
    }

    /** Milliseconds since the last pushed batch (any batch, also an empty one). */
    public long millisSinceLastBatch() {
        return stream.millisSinceLastBatch();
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
        return start(host, port, table, snapshot, minRefreshMillis, where, Boolean.getBoolean("qdb.progress"));
    }

    /** @param progress ask for PROGRESS markers (falls back to none when the plugin does not know them) */
    public static QuestDbSubscription start(String host, int port, String table, String snapshot,
            long minRefreshMillis, String where, boolean progress) throws InterruptedException {
        return start(host, port, table, snapshot, minRefreshMillis, where, progress, false);
    }

    /** @param failOnGap an append-only table: a gap in its rows fails it instead of being skipped */
    static QuestDbSubscription start(String host, int port, String table, String snapshot,
            long minRefreshMillis, String where, boolean progress, boolean failOnGap) throws InterruptedException {
        String w = where == null || where.isBlank() ? "" : " WHERE " + where.trim();
        String q = "SUBSCRIBE " + table;
        if (snapshot != null && !snapshot.isEmpty()) {
            q += snapshot.regionMatches(true, 0, "SINCE", 0, 5) ? " " + snapshot : " SNAPSHOT " + snapshot;
        }
        q += w + (progress ? ProgressMarkers.clause(0) : "");
        QuestDbSubscription s = new QuestDbSubscription(host, port, table, q, w, progress, failOnGap, 5_000_000L,
                TimeUnit.MILLISECONDS.toNanos(minRefreshMillis), ExecutionContext.getContext().getUpdateGraph());
        try {
            s.stream.start();
        } catch (IllegalStateException e) {
            String m = String.valueOf(e.getMessage()) + " " + (e.getCause() == null ? "" : e.getCause().getMessage());
            if (progress && (m.contains("usage:") || m.contains("only accepts"))) {
                log.warn().append("questdb pub/sub plugin has no PROGRESS marker; subscribing to ").append(table)
                        .append(" without").endl();
                return start(host, port, table, snapshot, minRefreshMillis, where, false, failOnGap);
            }
            throw e;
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

    /** the symbol filter this subscription was started with ("" = none), as {@code QuestDb.close(table, where)} matches it */
    public String filter() {
        return where.startsWith(" WHERE ") ? where.substring(7) : where;
    }

    public String tableName() {
        return table;
    }

    public boolean isClosed() {
        return closed || stream.isClosed();
    }

    /** runs once when this subscription closes (the registry in {@link QuestDb} removes it) */
    void onClose(Runnable r) {
        stream.onClose(r);
    }

    @Override
    public void close() {
        closed = true;
        stream.close();
    }

    // ---- stream thread --------------------------------------------------------------------

    private void onPush(QwpColumnBatch b) {
        if (definition == null) {
            defineFrom(b);
        } else if (verifyShape || b.getRowCount() == 0) {
            matchSchema(b);
        }
        verifyShape = false;
        final int n = b.getRowCount();
        if (n == 0) {
            return;
        }
        // PROGRESS markers: every table column of a marker row is NULL, so split them off before anything reads one
        int[] data = null;
        if (progress && opCol >= 0 && seqCol >= 0) {
            long[] mk = {-1};
            data = ProgressMarkers.dataRows(n, r -> b.getByteValue(bc(opCol), r), r -> b.getLongValue(bc(seqCol), r), mk);
            if (mk[0] >= 0) {
                markers.incrementAndGet();
                if (mk[0] > caughtUpTxn) {
                    caughtUpTxn = mk[0];
                }
            }
            if (data != null && data.length == 0) {
                return;
            }
        }
        final StreamConsumer cons = awaitConsumer();
        if (cons == null) {
            return;
        }
        int[] keep = data; // rows to deliver; null = all (resume filtering only right after a reconnect)
        int kept = data == null ? n : data.length;
        synchronized (dedup) {
            if (dedup.active()) {
                keep = dropResent(b, data, kept);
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
        stream.markReady();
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
            throw new qdb.deephaven.common.FatalStreamException("schema of " + table
                    + " changed (a column was dropped or retyped): re-create the table");
        }
    }

    /** the rows of a resumed stream's snapshot that were not delivered before (see {@link ResumeDedup}) */
    private int[] dropResent(QwpColumnBatch b, int[] rows, int n) {
        final int[] keep = new int[n];
        int kept = 0;
        boolean snapshotSeen = false;
        for (int i = 0; i < n; i++) {
            final int r = rows == null ? i : rows[i];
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
        return java.util.Arrays.copyOf(keep, kept);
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

    public String arrivalReport() {
        return arrival.report();
    }

    public void resetArrival() {
        arrival.reset();
    }

    @Override
    public String toString() {
        return "QuestDbSubscription{" + table + ", rows=" + rows + ", batches=" + batches + ", resubscribes="
                + resubscribes + ", skippedOnResume=" + skippedOnResume
                + (progress ? ", markers=" + markers + ", caughtUpTxn=" + caughtUpTxn : "") + "}";
    }
}
