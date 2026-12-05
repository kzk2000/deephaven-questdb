package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableReader;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.sql.Record;
import io.questdb.cairo.sql.RecordCursor;
import io.questdb.cairo.sql.RecordCursorFactory;
import io.questdb.cairo.sql.RecordMetadata;
import io.questdb.cairo.wal.WalDataRecord;
import io.questdb.cairo.wal.WalEventCursor;
import io.questdb.cairo.wal.WalEventReader;
import io.questdb.cairo.wal.WalReader;
import io.questdb.cairo.wal.WalTxnDetails;
import io.questdb.cairo.wal.WalTxnType;
import io.questdb.cairo.wal.WalUtils;
import io.questdb.cairo.wal.seq.SeqTxnTracker;
import io.questdb.cairo.wal.seq.TransactionLogCursor;
import io.questdb.cutlass.qwp.protocol.QwpConstants;
import io.questdb.griffin.SqlExecutionContext;
import io.questdb.log.Log;
import io.questdb.log.LogFactory;
import io.questdb.std.Misc;
import io.questdb.std.Numbers;
import io.questdb.std.str.Path;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/**
 * One per subscribed table. Tails the table's WAL behind the apply job (applied mode),
 * drops what QuestDB's dedup dropped, and fans each surviving row out to subscribers.
 * Single-threaded: driven by {@link PubSubServer}'s loop.
 *
 * <h3>Dedup</h3>
 * QuestDB records, per applied batch, whether the applied rows diverged from the raw WAL
 * ({@link SeqTxnTracker#getDedupSignalDivergenceSeqTxn()}). If a range did not diverge,
 * every WAL row landed as-is: publish as INSERT (fast path). Otherwise each row is
 * checked against {@link DedupIndex}, the last published value per key, after last-wins
 * collapsing inside the transaction: absent = INSERT, different = UPDATE,
 * byte-identical = dropped. Keys older than the dedup window are published as UPSERT.
 */
final class TableHub {
    static final byte OP_INSERT = 0;
    static final byte OP_UPDATE = 1;
    static final byte OP_UPSERT = 2;
    static final byte OP_SNAPSHOT = 3;

    private static final Log LOG = LogFactory.getLog(TableHub.class);
    final TableToken token;
    private final CairoEngine engine;
    private final PubSubConfig cfg;
    private final PinningContext sqlCtx;
    private final List<Subscriber> subs = new ArrayList<>();
    private final RowHasher hasher = new RowHasher();
    private final MappedRecord mrec = new MappedRecord();
    // One WalReader per WAL directory. A WalReader rebound to the same (wal, segment) folds only the
    // symbol events appended since its last bind; alternating between WALs on one shared reader
    // re-walks the segment's whole event file (one mremap per event, under QuestDB's global
    // FdCache lock) for every transaction, which made the hub fall behind the WAL purge.
    private static final int MAX_WAL_READERS = 64;
    private final java.util.HashMap<Integer, WalSlot> walSlots = new java.util.HashMap<>();
    private WalReader walReader;
    private final WalEventReader eventReader;
    private final Path path = new Path();
    private final LongLongMap txnKeys = new LongLongMap(1 << 12);
    // per-transaction symbol resolution (see MappedRecord.SymbolOverlay)
    private final TxnSymbols txnSymbols = new TxnSymbols();
    private TableReader symReader;
    private TableSchema schema;
    private int[] identityMap;
    private DedupIndex index;
    private long published;                   // highest seqTxn fully processed
    private long idleSince;
    // slow-path scratch
    private long[] kh = new long[1024];
    private long[] vh = new long[1024];
    private long[] tsa = new long[1024];
    // stats
    long rowsIn, rowsOut, rowsDropped;

    TableHub(CairoEngine engine, TableToken token, PubSubConfig cfg, PinningContext sqlCtx) {
        this.engine = engine;
        this.token = token;
        this.cfg = cfg;
        this.sqlCtx = sqlCtx;
        this.eventReader = new WalEventReader(engine.getConfiguration());
        try {
            init();
        } catch (Throwable t) {
            close();
            throw t;
        }
        idleSince = System.currentTimeMillis();
    }

    TableSchema schema() {
        return schema;
    }

    long published() {
        return published;
    }

    boolean isEmpty() {
        return subs.isEmpty();
    }

    long idleSince() {
        return idleSince;
    }

    void add(Subscriber s) {
        subs.add(s);
    }

    void remove(Subscriber s) {
        subs.remove(s);
        if (subs.isEmpty()) {
            idleSince = System.currentTimeMillis();
        }
    }

    /** Seed schema and the dedup index from the table, at the table's current applied seqTxn. */
    private void init() {
        long before;
        long maxTs;
        try (TableReader r = engine.getReader(token)) {
            before = r.getSeqTxn();
            schema = TableSchema.of(r.getMetadata());
            maxTs = r.getMaxTimestamp();
        }
        identityMap = new int[schema.columnCount()];
        for (int i = 0; i < identityMap.length; i++) {
            identityMap[i] = i;
        }
        closeWalSlots();
        index = null;
        long seeded = 0;
        if (schema.hasDedup) {
            long window = cfg.dedupWindowSeconds * (schema.nanos ? 1_000_000_000L : 1_000_000L);
            index = new DedupIndex(window);
            if (maxTs != Long.MIN_VALUE) {
                index.observe(maxTs);
                // Index the table state as of (at least) 'before'. Transactions after 'before' are
                // replayed by poll() on top of it, which converges to the same last-value-per-key.
                String sql = "SELECT " + schema.selectList() + " FROM '" + token.getTableName().replace("'", "''")
                        + "' WHERE " + schema.tsColumn() + " >= " + index.watermark();
                try (RecordCursorFactory f = engine.select(sql, sqlCtx); RecordCursor c = f.getCursor(sqlCtx)) {
                    Record rec = c.getRecord();
                    while (c.hasNext()) {
                        hasher.hash(rec, schema);
                        index.put(hasher.ts, hasher.keyHash, hasher.valueHash);
                        seeded++;
                    }
                } catch (Exception e) {
                    throw new IllegalStateException("could not seed dedup index: " + e.getMessage(), e);
                }
            }
        }
        published = before;
        LOG.info().$("pubsub hub ready [table=").$(token.getTableName())
                .$(", seqTxn=").$(published)
                .$(", columns=").$(schema.columnCount())
                .$(", dedupKeys=").$(schema.keyIndexes.length)
                .$(", seededKeys=").$(seeded).I$();
    }

    /**
     * Streams a consistent snapshot of rows with {@code ts >= now - seconds} (or all rows when
     * {@code seconds < 0}) into {@code sink}, and returns the seqTxn the snapshot reflects.
     * The subscriber then receives only rows of later transactions.
     */
    long snapshot(long seconds, Subscriber sink, SnapshotBuffer buf, String and) {
        if (seconds < 0) {
            return snapshotWhere("", sink, buf, and);
        }
        // The bound is computed here, not with SQL now(): this execution context never runs
        // initNow() (QuestDB's HTTP/PG processors do, per query), so now() was ~epoch 0 and every
        // SNAPSHOT <n>s|m|h|d returned the whole table.
        long nowMicros = engine.getConfiguration().getMicrosecondClock().getTicks();
        long fromMicros = nowMicros - Math.min(seconds, nowMicros / 1_000_000L) * 1_000_000L;
        return snapshotSince(schema.nanos ? fromMicros * 1_000L : fromMicros, sink, buf, and);
    }

    /** Snapshot of rows with {@code ts >= ticks} (designated timestamp units). */
    long snapshotSince(long ticks, Subscriber sink, SnapshotBuffer buf, String and) {
        return snapshotWhere(" WHERE " + schema.tsColumn() + " >= cast(" + ticks + " as "
                + (schema.nanos ? "timestamp_ns" : "timestamp") + ")", sink, buf, and);
    }

    /** Thrown out of a snapshot scan whose subscriber already ended its stream. */
    static final class SnapshotAborted extends IllegalStateException {
        SnapshotAborted() {
            super("snapshot aborted: subscriber ended");
        }
    }

    /** {@code and}: an extra predicate (the subscriber's filter) or null */
    private long snapshotWhere(String where, Subscriber sink, SnapshotBuffer buf, String and) {
        if (and != null) {
            where = where.isEmpty() ? " WHERE " + and : where + " AND " + and;
        }
        String sql = "SELECT " + schema.selectList() + " FROM '" + token.getTableName().replace("'", "''") + "'" + where;
        // One scan. The snapshot is stamped with the seqTxn of the reader that backs the cursor, so
        // the live tail starts exactly after it: nothing lost, nothing sent twice. (It used to read the
        // applied seqTxn after streaming and rescan up to 5 times when it moved, which at ~30 commits/s
        // is always: every rescan blocked the single pub/sub thread, i.e. every subscriber.)
        // Fallback when the pinned txn cannot be determined: the old before/after comparison.
        for (int attempt = 0; ; attempt++) {
            long before = -1;
            boolean pinned = false;
            long rows = 0;
            buf.mark();
            try (RecordCursorFactory f = engine.select(sql, sqlCtx)) {
                final long pre = currentReaderSeqTxn();
                sqlCtx.track(token.getDirName());
                RecordCursor c;
                try {
                    c = f.getCursor(sqlCtx);
                } finally {
                    before = sqlCtx.untrack();
                }
                try (c) {
                    pinned = before >= 0;
                    if (!pinned) {
                        before = pre; // never newer than the cursor's state: rows may repeat, never get lost
                    }
                    Record rec = c.getRecord();
                    mrec.of(rec, identityMap, schema.columnCount());
                    mrec.stream(OP_SNAPSHOT, before);
                    while (c.hasNext()) {
                        if (!sink.accepting()) {
                            // the subscriber ended its own stream (over pubsub.max.pending.rows): stop
                            // scanning, the single pub/sub thread must not read the rest of the table
                            LOG.info().$("pubsub snapshot aborted, subscriber ended [table=").$(token.getTableName())
                                    .$(", rows=").$(rows).I$();
                            throw new SnapshotAborted();
                        }
                        if (++rows > cfg.maxSnapshotRows) {
                            throw new IllegalStateException("snapshot exceeds pubsub.max.snapshot.rows=" + cfg.maxSnapshotRows);
                        }
                        sink.onRow(mrec);
                    }
                }
            } catch (IllegalStateException e) {
                throw e;
            } catch (Exception e) {
                throw new IllegalStateException("snapshot query failed: " + e.getMessage(), e);
            }
            LOG.info().$("pubsub snapshot [table=").$(token.getTableName()).$(", rows=").$(rows)
                    .$(", seqTxn=").$(before).$(", pinned=").$(pinned).$(", scans=").$(attempt + 1).I$();
            if (pinned) {
                return before;
            }
            // backing reader not identified: verify the table did not move (rescan otherwise)
            long after = currentReaderSeqTxn();
            if (after == before) {
                return before;
            }
            if (attempt >= 4) {
                // Table kept moving. 'before' is safe from loss: rows of (before, after] may
                // reach the subscriber twice (snapshot + live); never zero times.
                LOG.info().$("pubsub snapshot raced apply, accepting [table=").$(token.getTableName())
                        .$(", from=").$(before).$(", to=").$(after).I$();
                return before;
            }
            buf.rollback();
        }
    }

    private long currentReaderSeqTxn() {
        try (TableReader r = engine.getReader(token)) {
            return r.getSeqTxn();
        }
    }

    long appliedSeqTxn() {
        long w = engine.getTableSequencerAPI().getTxnTracker(token).getWriterTxn();
        return w < 0 ? published : w;
    }

    /** @return true when it did work */
    boolean poll() {
        try {
            return pollTxns();
        } finally {
            // Never keep a TableReader pinned between polls: its snapshot of the table holds
            // partitions open, so QuestDB cannot purge TTL-dropped / replaced partitions while
            // anyone is subscribed (disk kept growing, `reader_pool()` showed a reader hours old).
            releaseSymReader();
        }
    }

    private void releaseSymReader() {
        if (symReader != null) {
            Misc.free(symReader);
            symReader = null;
        }
    }

    private boolean pollTxns() {
        final SeqTxnTracker tracker = engine.getTableSequencerAPI().getTxnTracker(token);
        final long w = tracker.getWriterTxn();
        if (w <= published) {
            return false;
        }
        final boolean clean = !schema.hasDedup || isClean(tracker, published, w);
        int budget = cfg.maxRowsPerPoll;
        try (TransactionLogCursor cur = engine.getTableSequencerAPI().getCursor(token, published)) {
            while (budget > 0 && cur.hasNext()) {
                final long txn = cur.getTxn();
                if (txn <= published) {
                    continue;
                }
                if (txn > w) {
                    break;
                }
                final int walId = cur.getWalId();
                if (walId <= 0) {
                    // Structural (metadata) transaction: republish only if the shape changed.
                    TableSchema now;
                    try (TableReader r = engine.getReader(token)) {
                        now = TableSchema.of(r.getMetadata());
                    }
                    if (!now.sameAs(schema)) {
                        reset(QwpConstants.STATUS_SCHEMA_MISMATCH, "table schema changed at seqTxn " + txn);
                        return true;
                    }
                    published = txn;
                    continue;
                }
                final int segmentId = cur.getSegmentId();
                path.of(engine.getConfiguration().getDbRoot()).concat(token)
                        .concat(WalUtils.WAL_NAME_BASE).put(walId).slash().put(segmentId);
                WalEventCursor ec = WalTxnDetails.openWalEFile(path, eventReader, cur.getSegmentTxn(), txn);
                final byte type = ec.getType();
                if (!WalTxnType.isDataType(type)) {
                    String what = type == WalTxnType.TRUNCATE ? "TRUNCATE" : type == WalTxnType.SQL ? "UPDATE/ALTER"
                            : type == WalTxnType.MAT_VIEW_INVALIDATE ? "materialized view invalidation/refresh state" : "non-data change (WAL txn type " + type + ")";
                    reset(QwpConstants.STATUS_SCHEMA_MISMATCH, what + " at seqTxn " + txn + "; resnapshot and resubscribe");
                    return true;
                }
                WalEventCursor.DataInfo di = ec.getDataInfo();
                if (di.getDedupMode() == WalUtils.WAL_DEDUP_MODE_REPLACE_RANGE) {
                    reset(QwpConstants.STATUS_SCHEMA_MISMATCH, "REPLACE_RANGE at seqTxn " + txn + "; resnapshot and resubscribe");
                    return true;
                }
                final long lo = di.getStartRowID();
                final long hi = di.getEndRowID();
                txnSymbols.load(di);
                if (hi > lo) {
                    processRows(txn, walId, segmentId, lo, hi, clean);
                    budget -= (int) Math.min(hi - lo, Integer.MAX_VALUE);
                }
                published = txn;
            }
        } catch (Throwable t) {
            LOG.error().$("pubsub hub failed reading WAL [table=").$(token.getTableName())
                    .$(", publishedSeqTxn=").$(published).$(", error=").$(t).I$();
            // A WAL segment QuestDB already purged (the hub fell behind the apply/purge jobs) cannot be
            // read any more: end the streams with a plain reason; subscribers resubscribe with a
            // snapshot that covers the gap (the hub itself re-seeds from the table in reset()).
            final String msg = String.valueOf(t.getMessage());
            final boolean purged = msg.contains("does not exist") || msg.contains("could not open");
            reset(QwpConstants.STATUS_INTERNAL_ERROR, (purged ? "hub fell behind the WAL purge" : "stream interrupted")
                    + " at seqTxn " + published + " (" + msg + "); resnapshot and resubscribe");
        }
        return true;
    }

    private static boolean isClean(SeqTxnTracker t, long from, long to) {
        final long covered = t.getDedupSignalCoveredSeqTxn();   // read first (pairs with writer order)
        if (covered < to) {
            return false;
        }
        final long trackedFrom = t.getDedupSignalTrackedFromSeqTxn();
        final long divergence = t.getDedupSignalDivergenceSeqTxn();
        return trackedFrom != Numbers.LONG_NULL && from + 1 >= trackedFrom && divergence <= from;
    }

    /** a reader and its column map for one WAL directory; the map is rebuilt when its segment changes */
    private static final class WalSlot {
        final WalReader reader;
        int segmentId = -1;
        int[] map;

        WalSlot(WalReader reader) {
            this.reader = reader;
        }
    }

    private void closeWalSlots() {
        for (WalSlot s : walSlots.values()) {
            Misc.free(s.reader);
        }
        walSlots.clear();
        walReader = null;
    }

    private int[] walMap(WalSlot sl, int segmentId) {
        if (sl.map != null && sl.segmentId == segmentId) {
            return sl.map;
        }
        RecordMetadata m = sl.reader.getMetadata();
        int n = schema.columnCount();
        int[] map = new int[n];
        for (int i = 0; i < n; i++) {
            int c = m.getColumnIndexQuiet(schema.names[i]);
            map[i] = c >= 0 && m.getColumnType(c) == schema.types[i] ? c : -1;
        }
        sl.segmentId = segmentId;
        sl.map = map;
        return map;
    }

    private void processRows(long txn, int walId, int segmentId, long lo, long hi, boolean clean) {
        WalSlot sl = walSlots.get(walId);
        if (sl == null) {
            if (walSlots.size() >= MAX_WAL_READERS) {
                closeWalSlots();
            }
            sl = new WalSlot(new WalReader(engine.getConfiguration()));
            walSlots.put(walId, sl);
        }
        if (sl.segmentId != segmentId) {
            sl.map = null;
        }
        walReader = sl.reader;
        try {
            sl.reader.of(token, WalUtils.WAL_NAME_BASE + walId, segmentId, hi);
        } catch (Throwable t) {
            sl.map = null;
            throw t;
        }
        final WalDataRecord rec = (WalDataRecord) walReader.getDataCursor().getRecord();
        final int[] map = walMap(sl, segmentId);
        final int n = schema.columnCount();
        txnSymbols.bind(map);
        mrec.of(rec, map, n, txnSymbols);
        final int rows = (int) (hi - lo);
        rowsIn += rows;
        final boolean deliver = hasTakers(txn);

        if (!schema.hasDedup) {
            if (deliver) {
                mrec.stream(OP_INSERT, txn);
                for (long r = lo; r < hi; r++) {
                    rec.jumpTo(r);
                    fanOut();
                }
            }
            return;
        }

        if (clean) {
            // Nothing was deduped in this range: every WAL row is a new key in the table.
            mrec.stream(OP_INSERT, txn);
            for (long r = lo; r < hi; r++) {
                rec.jumpTo(r);
                hasher.hash(mrec, schema);
                index.observe(hasher.ts);
                index.put(hasher.ts, hasher.keyHash, hasher.valueHash);
                if (deliver) {
                    fanOut();
                }
            }
            return;
        }

        // Slow path. Pass 1: hash rows, last-wins per key inside the transaction.
        if (kh.length < rows) {
            int cap = Math.max(rows, kh.length * 2);
            kh = Arrays.copyOf(kh, cap);
            vh = Arrays.copyOf(vh, cap);
            tsa = Arrays.copyOf(tsa, cap);
        }
        txnKeys.clear();
        boolean intraDup = false;
        for (int i = 0; i < rows; i++) {
            rec.jumpTo(lo + i);
            hasher.hash(mrec, schema);
            kh[i] = hasher.keyHash;
            vh[i] = hasher.valueHash;
            tsa[i] = hasher.ts;
            index.observe(hasher.ts);
            if (txnKeys.get(kh[i]) != LongLongMap.MISSING) {
                intraDup = true;
            }
            txnKeys.put(kh[i], i + 1);
        }
        // Pass 2: classify survivors against what was last published.
        final long wm = index.watermark();
        for (int i = 0; i < rows; i++) {
            if (intraDup && txnKeys.get(kh[i]) != i + 1) {
                rowsDropped++;
                continue; // superseded within this transaction
            }
            byte op;
            if (tsa[i] < wm) {
                op = OP_UPSERT;
            } else {
                long prev = index.get(tsa[i], kh[i]);
                if (prev == LongLongMap.MISSING) {
                    op = OP_INSERT;
                } else if (prev == vh[i]) {
                    rowsDropped++;
                    continue; // identical duplicate: QuestDB kept the existing row
                } else {
                    op = OP_UPDATE;
                }
                index.put(tsa[i], kh[i], vh[i]);
            }
            if (deliver) {
                rec.jumpTo(lo + i);
                mrec.stream(op, txn);
                fanOut();
            }
        }
    }

    private boolean hasTakers(long txn) {
        for (int i = 0, n = subs.size(); i < n; i++) {
            if (subs.get(i).startSeqTxn() < txn) {
                return true;
            }
        }
        return false;
    }

    private void fanOut() {
        final long txn = mrec.getLong(schema.columnCount() + 1);
        for (int i = 0, n = subs.size(); i < n; i++) {
            Subscriber s = subs.get(i);
            if (s.startSeqTxn() < txn) {
                s.onRow(mrec);
            }
        }
        rowsOut++;
    }

    /** End every subscription with a message, then re-seed from the table's current state. */
    private void reset(byte status, String message) {
        LOG.info().$("pubsub hub reset [table=").$(token.getTableName()).$(", reason=").$(message).I$();
        List<Subscriber> copy = new ArrayList<>(subs);
        subs.clear();
        idleSince = System.currentTimeMillis();
        for (Subscriber s : copy) {
            s.onFailure(status, message);
        }
        Misc.free(symReader);
        symReader = null;
        txnSymbols.isSym = null;
        try {
            init();
        } catch (Throwable t) {
            LOG.error().$("pubsub hub re-init failed [table=").$(token.getTableName()).$(", error=").$(t).I$();
            throw t;
        }
    }

    /** Symbol values of one WAL transaction: keys below its clean count come from the table's
     * dictionary (stable once assigned), the rest from the transaction's own diff. */
    private final class TxnSymbols implements MappedRecord.SymbolOverlay {
        private final java.util.HashMap<Integer, Integer> cleanByWalCol = new java.util.HashMap<>();
        private final java.util.HashMap<Integer, java.util.HashMap<Integer, String>> diffByWalCol = new java.util.HashMap<>();
        private int[] walMapOfSchema;
        private boolean[] isSym;
        private int[] readerCol;

        void load(WalEventCursor.DataInfo di) {
            cleanByWalCol.clear();
            diffByWalCol.clear();
            io.questdb.cairo.wal.SymbolMapDiff d = di.nextSymbolMapDiff();
            while (d != null) {
                int col = d.getColumnIndex();
                cleanByWalCol.put(col, d.getCleanSymbolCount());
                java.util.HashMap<Integer, String> m = new java.util.HashMap<>();
                io.questdb.cairo.wal.SymbolMapDiffEntry e = d.nextEntry();
                while (e != null) {
                    m.put(e.getKey(), e.getSymbol().toString());
                    e = d.nextEntry();
                }
                diffByWalCol.put(col, m);
                d = di.nextSymbolMapDiff();
            }
        }

        void bind(int[] walMapOfSchema) {
            this.walMapOfSchema = walMapOfSchema;
            if (isSym == null) {
                isSym = new boolean[schema.columnCount()];
                readerCol = new int[schema.columnCount()];
                for (int i = 0; i < isSym.length; i++) {
                    isSym[i] = io.questdb.cairo.ColumnType.tagOf(schema.types[i]) == io.questdb.cairo.ColumnType.SYMBOL;
                    readerCol[i] = -1;
                }
            }
        }

        @Override
        public boolean isSymbol(int col) {
            return isSym[col];
        }

        @Override
        public CharSequence value(int col, int key) {
            final int walCol = walMapOfSchema[col];
            final Integer clean = cleanByWalCol.get(walCol);
            if (clean != null && key >= clean) {
                String v = diffByWalCol.get(walCol).get(key);
                if (v != null) {
                    return v;
                }
            }
            return tableSymbol(col, key);
        }

        private CharSequence tableSymbol(int col, int key) {
            if (symReader == null) {
                symReader = engine.getReader(token);
            }
            int rc = readerCol[col];
            if (rc < 0) {
                rc = readerCol[col] = symReader.getMetadata().getColumnIndexQuiet(schema.names[col]);
            }
            io.questdb.cairo.SymbolMapReader smr = symReader.getSymbolMapReader(rc);
            if (key >= smr.getSymbolCount()) {
                symReader.reload(); // committed after the reader was opened
                smr = symReader.getSymbolMapReader(rc);
            }
            return smr.valueOf(key);
        }
    }

    void close() {
        Misc.free(symReader);
        symReader = null;
        closeWalSlots();
        Misc.free(eventReader);
        Misc.free(path);
    }
}
