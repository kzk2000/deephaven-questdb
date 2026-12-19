package qdb.deephaven.tds;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Position index of one live QuestDB table for a Deephaven TableDataService (Java port of
 * the former Python LiveIndex). No Deephaven or QuestDB types: rows are {@link RowBatch}es supplied by
 * the integration layer.
 *
 * <p>Positions 0..size-1 are a sequence of segments, never reordered, never shrunk:
 * <ul>
 * <li>RANGE: rows with lo &lt;= ts &lt; hi that existed when the segment was published, exactly {@code count} of
 *     them, in {@link TotalOrder}. Hot (in RAM, up to {@code hotBudgetRows}) or re-read from QuestDB by one
 *     range query and fitted: trimmed to {@code count} / padded with null rows, minus the late rows excluded by
 *     key (or by a still unresolved upsert key, see {@link KeyProbe}). A cold RANGE evicted from RAM keeps a
 *     sparse position index (timestamp anchors), so a page fetches only the sub-range of the segment it needs.</li>
 * <li>LATE: rows that arrived after their RANGE was published (ts below the watermark W), appended at the end in
 *     total order per batch, kept in RAM. A late INSERT/SNAPSHOT row is excluded by key from its RANGE, so a
 *     re-read never displaces a counted row. Updates (op 1) and upserts (op 2) are appended as change-log rows;
 *     {@code last_by(keys)} gives current values. LATE rows are RAM only and never evicted: they are bounded by
 *     {@code maxLateRows} (default 1,000,000); beyond it the table FAILS with {@link TableFailedException}. With
 *     one shared writer stamping rows in commit order they should stay near zero, so watch {@link #lateRows()}.</li>
 * </ul>
 *
 * <p>Segment metadata is struct-of-arrays (no object per segment, about 70 bytes per segment) and
 * {@code coldMergeTicks > 0} merges adjacent cold, exclusion-free RANGEs into one wider RANGE: positions never
 * change, but a re-read then fits one wider segment, so a missing or extra row can shift positions over that
 * wider span instead of one {@code segmentTicks} segment (off by default).
 *
 * <p>Fold (settle 0 default): {@link #push} sorts the batch into the total order, rows with ts below the
 * watermark become LATE, the rest wait in pending, then {@code fold(now)} moves W to
 * {@code min(now - settle (aligned), newest pushed ts + 1)} and publishes the pending rows below it by extending
 * the last RANGE (or starting a new one). The second term is the stream watermark ({@link Config#streamWatermark}):
 * with one writer stamping in commit order every later row has a larger timestamp than every row already pushed,
 * so W never passes a row that is still in flight (with W = now alone, the rows the writer stamped between its
 * last flush and now arrived LATE in the next commit: every batch, under live load). With
 * settle 0 a batch folds synchronously inside {@code push}. With a non-zero settle, rows with ts >= now - settle
 * wait; folding is then triggered by the next push or by an explicit {@code fold(now)} the caller schedules.
 * A newly visible row is always in RAM: it never needs a QuestDB read.
 *
 * <p>Threading: the index is NOT thread safe. The caller holds one lock around {@code push}, {@code fold},
 * {@link #plan} and {@link #recordRead}, and calls {@link #execute} (the I/O) outside it:
 * <pre>
 *   Plan p; synchronized (lock) { p = index.plan(offset, n); }
 *   Page page = LiveIndex.execute(p, fetcher, order);      // static, touches no index state
 *   synchronized (lock) { index.recordRead(page); }
 * </pre>
 * If a re-read reports {@code extra > 0} a late row's exclusion may not be known yet (applied by QuestDB but not
 * pushed): wait until {@link #maxSeq()} reaches QuestDB's applied transaction and read again, as
 * {@code LiveFeed.read} does in Python.
 *
 * <p>Settle: every table here ({@code trades}, {@code perps_liquidity}, {@code orderbooks}, {@code bbo}) is
 * stamped by one writer clock in commit order and runs at settle 0. A table stamped by several clients would
 * need {@code settle >= its lateness} (rows can commit up to a flush after their stamp), otherwise rows arrive
 * below the watermark as LATE rows.
 *
 * <p>Subscription order: start the SUBSCRIBE before taking the HISTOGRAM that counts history (a row committed
 * between the two would otherwise be in neither); rows the stream re-sends below {@code w0} / {@code f0} are
 * dropped as already counted.
 *
 * <p>Ticks: all timestamps are in the table's ticks (ns for TIMESTAMP_NS); the config says how large a
 * microsecond-aligned boundary, a segment and the settle are in those ticks.
 */
public final class LiveIndex {

    /** Thrown by {@link #push} (and every later push) once more than {@code maxLateRows} rows arrived late. */
    public static final class TableFailedException extends qdb.deephaven.common.FatalStreamException {
        private static final long serialVersionUID = 1L;

        public TableFailedException(String msg) {
            super(msg);
        }
    }

    /** Configuration; fields have the defaults documented, set what you need. */
    public static final class Config {
        public final RowOrder order;
        public final long w0, f0;
        public final HistoryIndex.Bounds history;
        /**
         * wait before rows below now are published; 0 = fold at once. Default 0 (writer-stamped tables). A table
         * stamped by several clients needs at least its lateness (e.g. 0.3 s in ticks). SUBSCRIBE must start before
         * the HISTOGRAM that supplies {@code history} / {@code f0}.
         */
        public long settleTicks = 0;
        /** alignment of the clock watermark {@code now - settle} in ticks (default 1000 = 1 us in ns) */
        public long alignTicks = 1000;
        /**
         * W never passes the newest pushed timestamp + 1 (default on). Exact for a writer stamping in commit order
         * (a later commit never holds an older stamp); for any other table it only lowers W, so it never makes a
         * row late that the clock watermark alone would publish in time, and it adds no latency (every received
         * row is at most the newest pushed timestamp).
         */
        public boolean streamWatermark = true;
        /** a growing RANGE is extended until it spans this many ticks (default 1 s in ns) */
        public long segmentTicks = 1_000_000_000L;
        /** hot rows kept in RAM before the oldest RANGEs are evicted (default 1,000,000) */
        public long hotBudgetRows = 1_000_000;
        /** LATE rows are never evicted: more than this fails the table with a clear error (default 1,000,000) */
        public long maxLateRows = 1_000_000;
        /** merge adjacent evicted RANGEs without exclusions up to this span (ticks); 0 = off (default) */
        public long coldMergeTicks = 0;
        /** an evicted RANGE keeps one timestamp anchor per this many rows for sub-range fetches (default 4096) */
        public int anchorRows = 4096;
        /** adaptive settle from the observed arrival lag; off by default */
        public boolean adaptive = false;
        public long minSettle = -1; // default settleTicks
        public long maxSettle = -1; // default 20 * settleTicks
        public double settleQuantile = 0.99;
        /** keep lag samples of this many ticks (negative = unlimited) */
        public long settleWindow = -1;
        public int samplesPerBatch = 32;
        public int maxSamples = 4096;
        /**
         * Key store answering late upserts into evicted RANGEs at once (see {@link KeyStore}); null = off (they
         * wait for a {@link KeyProbe} via {@link #resolveUnknownKeys}). With a store, an upsert below
         * {@link KeyStore#covers} (older than the key horizon or the history key load) fails the table: resync.
         */
        public KeyStore keys = null;
        /**
         * Settle safety net: when more than {@code safetyLateRows} INSERT rows arrive late (below the watermark)
         * within {@code safetyWindowTicks}, the settle is raised (to max(2 x settle, 1.25 x the largest lag of
         * those rows), at most {@code safetyMaxSettle}) and {@code onSettleRaised} is told; {@code safetyDecayTicks}
         * lowers it again. Off by default (the integration turns it on).
         */
        public boolean safetyNet = false;
        public long safetyWindowTicks = 10_000_000_000L;
        public long safetyLateRows = 100;
        public long safetyMaxSettle = 2_000_000_000L;
        /**
         * A raised settle goes back to {@code settleTicks} after this many ticks without a late INSERT row
         * (default 60 s; 0 = never lowered; doubled after every raise that follows a lowering, up to 64 x).
         * Lowering never moves W back, so it is always safe.
         */
        public long safetyDecayTicks = 60_000_000_000L;
        public SettleListener onSettleRaised = null;

        /**
         * @param w0 first live watermark: the subscription's SINCE (history below it is in {@code history})
         * @param f0 applied transaction history was counted at (exactly: {@link HistoryIndex#fromPinnedBuckets}):
         *     pushed rows with ts &lt; w0 and seq &lt;= f0 are already in history and are dropped
         */
        public Config(RowOrder order, long w0, long f0, HistoryIndex.Bounds history) {
            this.order = order;
            this.w0 = w0;
            this.f0 = f0;
            this.history = history;
        }
    }

    /** Told when the safety net raises the settle (called under the index lock: log, do not block). */
    @FunctionalInterface
    public interface SettleListener {
        void raised(long oldSettle, long newSettle, long lateRowsInWindow, long maxLagTicks);

        /** the safety net lowered a raised settle again (no late rows for {@code safetyDecayTicks}) */
        default void lowered(long oldSettle, long newSettle) {
        }
    }

    /** Counters ({@link #stats()}). */
    public record Stats(
            long size, int segments, long watermark, long settle, long pendingRows, long hotRows, long lateRows,
            long extraRows, long missingRows, long updatedInPlace, long upsertUnknown, long unattributedExtra,
            long unresolvedKeys, long metadataBytes, long keyStoreKeys, long keyStoreBytes, long keysAnsweredLocally,
            long settleRaises, long progressTxn, long maxSeq, long settleLowers, long maxTs) {}

    /** What a page needs, captured under the caller's lock (references to immutable rows, copied exclusions). */
    public record Plan(List<Item> items) {}

    public sealed interface Item permits RowsItem, CutItem {}

    /** rows served from RAM */
    public record RowsItem(List<Piece> pieces) implements Item {}

    /**
     * Positions [a, b) of the sub-range [lo, hi) of the RANGE [segLo, segHi), which held {@code count} rows when
     * published (a, b relative to that sub-range), minus {@code excl} (key -> n); {@code unresolved}: keys of late
     * upserts not yet known to be new rows.
     */
    public record CutItem(long segLo, long segHi, long lo, long hi, long count, Map<Object, Integer> excl,
            Set<Object> unresolved, long a, long b) implements Item {}

    /** A late upsert in an evicted RANGE waiting for {@link KeyProbe}. */
    public record PendingKey(long ts, long lo, long hi, Object key, long seq) {}

    private static final byte RANGE = 0, LATE = 1;

    private final RowOrder order;
    private final long w0, f0;
    private final long alignTicks, segmentTicks, maxLateRows, coldMergeTicks;
    private final int anchorRows;
    private long hotBudget;
    private final boolean adaptive;
    private long minSettle;
    private final long maxSettle, settleWindow;
    private final KeyStore keys;
    private final boolean safetyNet;
    private final long safetyWindow, safetyLateRows, safetyMaxSettle, safetyDecay, baseSettle;
    private final boolean streamWatermark;
    private long maxTs = Long.MIN_VALUE; // newest timestamp of any pushed row (stream watermark)
    private long lastLateAt = Long.MIN_VALUE / 4, settleLowers, decayWindow;
    private final SettleListener onSettleRaised;
    private long safeStart = Long.MIN_VALUE / 4, safeCount, safeMaxLag, settleRaises, keysAnsweredLocally;
    private long progressTxn = -1;
    private final double settleQuantile;
    private final int samplesPerBatch, maxSamples;

    // segment metadata, struct of arrays (index = segment number, positions never change)
    private int nSeg;
    private byte[] kind = new byte[16];
    private long[] segPos = new long[16], cnt = new long[16], lo = new long[16], hi = new long[16];
    private Chunks[] rows = new Chunks[16]; // LATE: the rows; RANGE: hot rows while cached (null when evicted)
    private Object[] excl = new Object[16]; // Map<Object,Integer>: late inserts inside [lo, hi), removed on re-read
    private Object[] unres = new Object[16]; // List<PendingKey>: late upserts of an evicted RANGE, unresolved
    private long[][] anTs = new long[16][], anPos = new long[16][]; // sparse anchors of evicted RANGEs
    private int[] rangeIdx = new int[16]; // segment numbers of the RANGEs, ascending lo
    private int nRange;
    private int evictSeg; // segments below this index are evicted or LATE

    private long size, w, settle;
    private final ArrayList<RowBatch> pending = new ArrayList<>();
    private boolean pendingUpdates;
    private long pendingRows, hotRows, lateRows, extraRows, missingRows, updatedInPlace, upsertUnknown;
    private long unattributedExtra, unresolvedKeys;
    private long maxSeq;
    private long lastReadExtra;
    private TableFailedException failed;

    // adaptive settle samples (arrival tick, lag ticks) in a window [head, tail)
    private long[] sampleAt = new long[64], sampleLag = new long[64];
    private int sampleHead, sampleTail;
    private long samplesSeen, settleAt = -1_000_000_000L;

    private final ArrayList<RowBatch> runs = new ArrayList<>(), rest = new ArrayList<>();

    public LiveIndex(Config c) {
        order = c.order;
        w0 = c.w0;
        f0 = c.f0;
        w = c.w0;
        settle = c.settleTicks;
        alignTicks = Math.max(1, c.alignTicks);
        segmentTicks = c.segmentTicks;
        maxLateRows = c.maxLateRows;
        coldMergeTicks = c.coldMergeTicks;
        anchorRows = Math.max(1, c.anchorRows);
        hotBudget = c.hotBudgetRows;
        adaptive = c.adaptive;
        minSettle = c.minSettle < 0 ? c.settleTicks : c.minSettle;
        maxSettle = c.maxSettle < 0 ? 20 * c.settleTicks : c.maxSettle;
        settleQuantile = c.settleQuantile;
        settleWindow = c.settleWindow;
        samplesPerBatch = c.samplesPerBatch;
        maxSamples = c.maxSamples;
        maxSeq = c.f0;
        keys = c.keys;
        safetyNet = c.safetyNet;
        safetyWindow = c.safetyWindowTicks;
        safetyLateRows = c.safetyLateRows;
        safetyMaxSettle = c.safetyMaxSettle;
        safetyDecay = c.safetyDecayTicks;
        decayWindow = c.safetyDecayTicks;
        baseSettle = c.settleTicks;
        streamWatermark = c.streamWatermark;
        onSettleRaised = c.onSettleRaised;
        long[] b = c.history.bounds(), cum = c.history.cum();
        for (int k = 0; k + 1 < cum.length; k++) {
            long n = cum[k + 1] - cum[k];
            if (n > 0) append(RANGE, n, b[k], b[k + 1], null);
        }
    }

    // ---- building ------------------------------------------------------------------------

    private int append(byte k, long count, long l, long h, Chunks r) {
        if (nSeg == kind.length) grow(nSeg * 2);
        int i = nSeg++;
        kind[i] = k;
        segPos[i] = size;
        cnt[i] = count;
        lo[i] = l;
        hi[i] = h;
        rows[i] = r;
        if (k == RANGE) {
            if (nRange == rangeIdx.length) rangeIdx = Arrays.copyOf(rangeIdx, nRange * 2);
            rangeIdx[nRange++] = i;
        }
        size += count;
        return i;
    }

    private void grow(int cap) {
        kind = Arrays.copyOf(kind, cap);
        segPos = Arrays.copyOf(segPos, cap);
        cnt = Arrays.copyOf(cnt, cap);
        lo = Arrays.copyOf(lo, cap);
        hi = Arrays.copyOf(hi, cap);
        rows = Arrays.copyOf(rows, cap);
        excl = Arrays.copyOf(excl, cap);
        unres = Arrays.copyOf(unres, cap);
        anTs = Arrays.copyOf(anTs, cap);
        anPos = Arrays.copyOf(anPos, cap);
    }

    /** segment number of the RANGE holding ts, or -1 */
    private int rangeOf(long ts) {
        int a = 0, b = nRange; // first RANGE with lo > ts
        while (a < b) {
            int m = (a + b) >>> 1;
            if (lo[rangeIdx[m]] <= ts) a = m + 1;
            else b = m;
        }
        if (a > 0) {
            int s = rangeIdx[a - 1];
            if (lo[s] <= ts && ts < hi[s]) return s;
        }
        return -1;
    }

    /** first index in a[0..n) with a[i] > v */
    private static int upperBound(long[] a, int n, long v) {
        int l = 0, h = n;
        while (l < h) {
            int m = (l + h) >>> 1;
            if (a[m] <= v) l = m + 1;
            else h = m;
        }
        return l;
    }

    /** first index in a[0..n) with a[i] >= v */
    private static int lowerBound(long[] a, int n, long v) {
        int l = 0, h = n;
        while (l < h) {
            int m = (l + h) >>> 1;
            if (a[m] < v) l = m + 1;
            else h = m;
        }
        return l;
    }

    /** first row of a (ts ordered) batch with ts >= t */
    private static int lowerBoundTs(RowBatch b, long t) {
        int l = 0, h = b.size();
        while (l < h) {
            int m = (l + h) >>> 1;
            if (b.ts(m) < t) l = m + 1;
            else h = m;
        }
        return l;
    }

    @SuppressWarnings("unchecked")
    private void addExclusion(int s, Object key) {
        if (excl[s] == null) excl[s] = new HashMap<Object, Integer>();
        ((Map<Object, Integer>) excl[s]).merge(key, 1, Integer::sum);
    }

    @SuppressWarnings("unchecked")
    private boolean excluded(int s, Object key) {
        return excl[s] != null && ((Map<Object, Integer>) excl[s]).getOrDefault(key, 0) > 0;
    }

    @SuppressWarnings("unchecked")
    private List<PendingKey> pendingOf(int s) {
        return (List<PendingKey>) unres[s];
    }

    /**
     * A late upsert below W inside RANGE {@code s}: is the key a new row (the frozen count lacks it, so a re-read
     * must exclude it) or a replacement? A hot RANGE is exactly what was counted: decided at once. An evicted
     * one cannot be asked here: the key waits for {@link KeyProbe} ({@link #resolveUnknownKeys}).
     */
    private void classifyUpsert(int s, long ts, Object key, long hash, long seq) {
        if (excluded(s, key)) return; // replaces a late row, already excluded
        List<PendingKey> p = pendingOf(s);
        if (p != null) {
            for (PendingKey k : p) if (k.key().equals(key)) return;
        }
        if (rows[s] != null) {
            if (!rows[s].contains(ts, key)) addExclusion(s, key);
            return;
        }
        if (keys != null) { // covered (checked before any mutation in push): answered locally, exactly
            keysAnsweredLocally++;
            if (!keys.contains(ts, hash)) addExclusion(s, key);
            return;
        }
        if (p == null) unres[s] = p = new ArrayList<PendingKey>();
        p.add(new PendingKey(ts, lo[s], hi[s], key, seq));
        unresolvedKeys++;
    }

    /** upserts of evicted RANGEs still waiting for {@link #resolve} (copy, under the caller's lock) */
    public List<PendingKey> unresolved() {
        List<PendingKey> out = new ArrayList<>();
        for (int i = 0; i < nSeg; i++) {
            if (unres[i] != null) out.addAll(pendingOf(i));
        }
        return out;
    }

    /** Applies a probe answer (under the lock): a new key is excluded like a late insert. False when gone. */
    public boolean resolve(PendingKey k, boolean isNew) {
        int s = rangeOf(k.ts());
        if (s < 0 || unres[s] == null || !pendingOf(s).remove(k)) return false;
        if (pendingOf(s).isEmpty()) unres[s] = null;
        unresolvedKeys--;
        if (isNew) addExclusion(s, k.key());
        return true;
    }

    /**
     * Resolves every pending upsert key: copies them under {@code lock}, asks {@code probe} outside it, applies
     * the answers under it. A probe failure leaves the rest pending (they are retried by the next call).
     */
    public static int resolveUnknownKeys(Object lock, LiveIndex index, KeyProbe probe) throws IOException {
        List<PendingKey> todo;
        synchronized (lock) {
            todo = index.unresolved();
        }
        int done = 0;
        for (PendingKey k : todo) {
            boolean isNew = probe.isNew(k.lo(), k.hi(), k.key(), k.seq());
            synchronized (lock) {
                if (index.resolve(k, isNew)) done++;
            }
        }
        return done;
    }

    /**
     * One pushed batch (qdb.pubsub rows incl. snapshot rows), received at {@code receivedTicks} (default: now).
     * Returns true when the size grew (call the size listener outside the lock).
     *
     * @throws TableFailedException when more than {@code maxLateRows} rows arrived late (and on every later call)
     */
    public boolean push(RowBatch batch, long nowTicks) {
        return push(batch, nowTicks, nowTicks);
    }

    public boolean push(RowBatch batch, long nowTicks, long receivedTicks) {
        if (failed != null) throw failed;
        boolean grew = false;
        int n = batch.size();
        if (n > 0) {
            boolean updates = false;
            long m = -1;
            long mt = maxTs;
            for (int i = 0; i < n; i++) {
                long s = batch.seq(i);
                if (s > m) m = s;
                long t = batch.ts(i);
                if (t > mt) mt = t;
                int op = batch.op(i);
                if (op == Op.UPDATE || op == Op.UPSERT) updates = true;
            }
            if (m > maxSeq) maxSeq = m;
            maxTs = mt; // W is computed in fold: rows of this batch are classified against the W before it
            RowBatch below = null, above = null;
            if (!updates) {
                RowBatch s = TotalOrder.sorted(batch, order);
                int cut = lowerBoundTs(s, w);
                below = cut == 0 ? null : (cut == n ? s : s.slice(0, cut));
                above = cut == n ? null : (cut == 0 ? s : s.slice(cut, n - cut));
            } else {
                // arrival order matters for update collapsing: split stably, collapse what stays pending
                int[] bi = new int[n], ai = new int[n];
                int nb = 0, na = 0;
                for (int i = 0; i < n; i++) {
                    if (batch.ts(i) < w) bi[nb++] = i;
                    else ai[na++] = i;
                }
                if (nb > 0) below = TotalOrder.sorted(batch.select(bi, nb), order);
                if (na > 0) above = TotalOrder.sorted(collapseLast(batch.select(ai, na)), order);
            }
            if (adaptive) observeLag(batch, receivedTicks);
            if (below != null) {
                below = dropCounted(below);
                int nl = below == null ? 0 : below.size();
                if (nl > 0) {
                    if (keys != null) checkKeyHorizon(below, nl);
                    if (lateRows + nl > maxLateRows) {
                        failed = new TableFailedException("more than " + maxLateRows + " late rows (rows that arrived "
                                + "after their segment was published; they are kept in RAM and never evicted): "
                                + (lateRows + nl) + " so far, settle " + settle + " ticks (" + settleRaises
                                + " safety-net raises). Either the writer's timestamps are not in commit order or the "
                                + "settle is below the table's lateness: a client-stamped table needs settle >= its "
                                + "lateness (e.g. settle_ms=300), only a writer-stamped table runs at settle 0. "
                                + "Re-create the live table with a larger settle_ms (or max_late_rows if the RAM is "
                                + "there), or fix the stamping.");
                        throw failed;
                    }
                    grew = true;
                    for (int i = 0; i < nl; i++) {
                        int op = below.op(i);
                        if (op == Op.INSERT || op == Op.SNAPSHOT) {
                            int s = rangeOf(below.ts(i));
                            if (s >= 0) addExclusion(s, below.key(i));
                        } else if (op == Op.UPDATE) {
                            updatedInPlace++;
                        } else if (op == Op.UPSERT) {
                            upsertUnknown++;
                            int s = rangeOf(below.ts(i));
                            if (s >= 0) classifyUpsert(s, below.ts(i), below.key(i), below.keyHash(i), below.seq(i));
                        }
                    }
                    lateRows += nl;
                    if (safetyNet) noteLate(below, nl, receivedTicks);
                    int last = nSeg - 1;
                    if (last >= 0 && kind[last] == LATE) {
                        rows[last].add(below);
                        cnt[last] += nl;
                        size += nl;
                    } else {
                        Chunks c = new Chunks();
                        c.add(below);
                        append(LATE, nl, 0, 0, c);
                    }
                }
            }
            if (above != null) {
                pending.add(above);
                pendingRows += above.size();
                pendingUpdates |= updates;
            }
            if (keys != null) { // after classification: an upsert is judged against the keys before it
                for (int i = 0; i < n; i++) keys.add(batch.ts(i), batch.keyHash(i));
                keys.expire(nowTicks);
            }
        }
        return fold(nowTicks) | grew;
    }

    /** fails the table (before any mutation) on a late upsert into an evicted RANGE the key store cannot answer */
    private void checkKeyHorizon(RowBatch below, int nl) {
        for (int i = 0; i < nl; i++) {
            if (below.op(i) != Op.UPSERT) continue;
            long ts = below.ts(i);
            int s = rangeOf(ts);
            if (s < 0 || rows[s] != null || keys.covers(ts)) continue;
            failed = new TableFailedException("late upsert at ts " + ts + " is older than the key store covers (from "
                    + keys.coveredFrom() + "): it cannot be told from a replacement, so positions of its segment "
                    + "could shift. Resync: re-create the live table (it counts history again), or raise "
                    + "key_horizon_seconds to cover how far back the writer upserts.");
            throw failed;
        }
    }

    /** safety net: too many late INSERT rows in the window raise the settle (lowered again by lowerSettle) */
    private void noteLate(RowBatch below, int nl, long now) {
        if (now - safeStart > safetyWindow) {
            safeStart = now;
            safeCount = 0;
            safeMaxLag = 0;
        }
        for (int i = 0; i < nl; i++) {
            int op = below.op(i);
            if (op != Op.INSERT && op != Op.SNAPSHOT) continue; // updates / upserts are below W by nature
            safeCount++;
            lastLateAt = now;
            safeMaxLag = Math.max(safeMaxLag, now - below.ts(i));
        }
        if (safeCount <= safetyLateRows) return;
        long target = Math.max(2 * settle, safeMaxLag + safeMaxLag / 4);
        target = Math.max(target, alignTicks);
        target += Math.floorMod(-target, alignTicks);
        target = Math.min(target, safetyMaxSettle);
        long lateInWindow = safeCount, lag = safeMaxLag;
        safeStart = now;
        safeCount = 0;
        safeMaxLag = 0;
        if (target <= settle) return;
        long old = settle;
        if (settleLowers > 0) decayWindow = Math.min(2 * decayWindow, 64 * safetyDecay); // lateness came back
        settle = target;
        minSettle = Math.max(minSettle, target);
        settleRaises++;
        if (onSettleRaised != null) onSettleRaised.raised(old, target, lateInWindow, lag);
    }

    /**
     * A raised settle goes back to the configured one once no row was late for {@code safetyDecayTicks}. If the
     * lateness returns, the net raises it again after {@code safetyLateRows} late rows (each of them exact) and
     * the next lowering waits twice as long (up to 64 x), so a table that is really late settles at the raise.
     */
    private void lowerSettle(long now) {
        if (now - lastLateAt < decayWindow) return;
        long old = settle, target = baseSettle;
        settle = target;
        settleLowers++;
        if (onSettleRaised != null) onSettleRaised.lowered(old, target);
    }

    /** number of times the safety net lowered a raised settle again */
    public long settleLowers() {
        return settleLowers;
    }

    /** newest timestamp of any pushed row (Long.MIN_VALUE before the first) */
    public long maxTs() {
        return maxTs;
    }

    /**
     * A progress marker (or any proof) that the stream delivered every row up to {@code txn}: page reads waiting
     * for QuestDB's applied transaction ({@link PageReader}) stop waiting once it is reached.
     */
    public void noteProgress(long txn) {
        if (txn > maxSeq) maxSeq = txn;
        if (txn > progressTxn) progressTxn = txn;
    }

    /** number of safety-net settle raises */
    public long settleRaises() {
        return settleRaises;
    }

    /** rows of a ts-ordered batch already counted in history (ts < w0 and seq <= f0) removed */
    private RowBatch dropCounted(RowBatch b) {
        int n = b.size();
        int[] keep = null;
        int kept = 0;
        for (int i = 0; i < n; i++) {
            if (b.ts(i) >= w0) { // ordered by ts: the rest is live
                if (keep != null) for (int j = i; j < n; j++) keep[kept++] = j;
                break;
            }
            long s = b.seq(i);
            boolean counted = s >= 0 && s <= f0;
            if (counted && keep == null) {
                keep = new int[n];
                for (int j = 0; j < i; j++) keep[kept++] = j;
            } else if (!counted && keep != null) {
                keep[kept++] = i;
            }
        }
        if (keep == null) return b;
        return kept == 0 ? null : b.select(keep, kept);
    }

    /** last occurrence of every key, in original order */
    private static RowBatch collapseLast(RowBatch b) {
        int n = b.size();
        Object[] keys = new Object[n];
        HashMap<Object, Integer> last = new HashMap<>(n * 2);
        for (int i = 0; i < n; i++) {
            keys[i] = b.key(i);
            last.put(keys[i], i);
        }
        if (last.size() == n) return b;
        int[] keep = new int[last.size()];
        int k = 0;
        for (int i = 0; i < n; i++) {
            if (last.get(keys[i]) == i) keep[k++] = i;
        }
        return b.select(keep, k);
    }

    private void observeLag(RowBatch batch, long now) {
        int taken = 0;
        for (int i = 0; i < batch.size() && taken < samplesPerBatch; i++) {
            if (batch.op(i) != Op.INSERT) continue;
            taken++;
            if (sampleTail == sampleAt.length) {
                int live = sampleTail - sampleHead;
                if (sampleHead > 0 && live < sampleAt.length / 2) {
                    System.arraycopy(sampleAt, sampleHead, sampleAt, 0, live);
                    System.arraycopy(sampleLag, sampleHead, sampleLag, 0, live);
                } else {
                    sampleAt = Arrays.copyOfRange(sampleAt, sampleHead, sampleHead + live + live + 1);
                    sampleLag = Arrays.copyOfRange(sampleLag, sampleHead, sampleHead + live + live + 1);
                }
                sampleHead = 0;
                sampleTail = live;
            }
            sampleAt[sampleTail] = now;
            sampleLag[sampleTail] = Math.max(0, now - batch.ts(i));
            sampleTail++;
            samplesSeen++;
        }
        if (sampleTail - sampleHead > maxSamples) sampleHead = sampleTail - maxSamples;
        if (settleWindow >= 0) {
            long cutoff = now - settleWindow;
            while (sampleHead < sampleTail && sampleAt[sampleHead] < cutoff) sampleHead++;
        }
        int live = sampleTail - sampleHead;
        if (live > 0 && samplesSeen - settleAt >= 100) {
            long[] lags = Arrays.copyOfRange(sampleLag, sampleHead, sampleTail);
            Arrays.sort(lags);
            long q = lags[Math.min(live - 1, (int) (live * settleQuantile))];
            settle = Math.max(minSettle, Math.min(maxSettle, q + q / 5));
            settleAt = samplesSeen;
        }
    }


    /**
     * Moves the watermark to {@code now - settle} (aligned) and publishes the pending rows below it. Returns true
     * when the size grew. Cheap when nothing is pending; call it from the caller's timer only when settle > 0.
     */
    public boolean fold(long nowTicks) {
        if (settle > baseSettle && safetyDecay > 0 && !adaptive) lowerSettle(nowTicks);
        long wNew = nowTicks - settle;
        wNew -= Math.floorMod(wNew, alignTicks);
        if (streamWatermark) {
            // never above the newest pushed row + 1: rows stamped since then may still be in flight. Before the
            // first row W stays at w0.
            wNew = Math.min(wNew, maxTs == Long.MIN_VALUE ? w : maxTs + 1);
        }
        if (wNew <= w) return false;
        RowBatch folded = null;
        if (!pending.isEmpty()) {
            runs.clear();
            rest.clear();
            long restRows = 0;
            for (int i = 0, np = pending.size(); i < np; i++) {
                RowBatch c = pending.get(i);
                int cut = lowerBoundTs(c, wNew);
                if (cut == c.size()) {
                    runs.add(c);
                } else if (cut == 0) {
                    rest.add(c);
                    restRows += c.size();
                } else {
                    runs.add(c.slice(0, cut));
                    RowBatch r = c.slice(cut, c.size() - cut);
                    rest.add(r);
                    restRows += r.size();
                }
            }
            if (runs.size() == 1) {
                folded = runs.get(0);
            } else if (runs.size() > 1) {
                folded = runs.get(0).concat(runs);
                if (pendingUpdates) folded = collapseLast(folded);
                folded = TotalOrder.sorted(folded, order);
            }
            pending.clear();
            pending.addAll(rest);
            pendingRows = restRows;
            if (pending.isEmpty()) pendingUpdates = false;
            runs.clear();
            rest.clear();
        }
        long from = w;
        w = wNew;
        int last = nSeg - 1;
        boolean mergeable = last >= 0 && kind[last] == RANGE && hi[last] == from && wNew - lo[last] < segmentTicks;
        if (folded == null || folded.size() == 0) {
            if (mergeable) hi[last] = wNew; // extend over the empty interval: no positions change
            return false;
        }
        int n = folded.size();
        if (mergeable && rows[last] != null) {
            hi[last] = wNew;
            rows[last].add(folded); // later timestamps than every hot row: total order kept
            cnt[last] += n;
            size += n;
        } else {
            Chunks c = new Chunks();
            c.add(folded);
            append(RANGE, n, from, wNew, c);
        }
        hotRows += n;
        evict();
        return true;
    }

    private void evict() {
        if (hotRows <= hotBudget) return;
        boolean any = false;
        while (evictSeg < nSeg - 1) { // oldest first; never the segment still growing
            int s = evictSeg++;
            if (kind[s] == RANGE && rows[s] != null) {
                Chunks.LongBuf t = new Chunks.LongBuf(), p = new Chunks.LongBuf();
                rows[s].anchors(anchorRows, t, p);
                if (t.n > 0) {
                    anTs[s] = t.toArray();
                    anPos[s] = p.toArray();
                }
                hotRows -= cnt[s];
                rows[s] = null;
                any = true;
                if (hotRows <= hotBudget) break;
            }
        }
        if (any && coldMergeTicks > 0) mergeCold();
    }

    private boolean canMerge(int a, int b) {
        return kind[a] == RANGE && kind[b] == RANGE && rows[a] == null && rows[b] == null && excl[a] == null
                && excl[b] == null && unres[a] == null && unres[b] == null && hi[a] == lo[b]
                && hi[b] - lo[a] <= coldMergeTicks;
    }

    /** Merges adjacent evicted RANGEs (positions unchanged) in one pass over the evicted prefix. */
    private void mergeCold() {
        int w = 0, end = evictSeg;
        for (int i = 0; i < end; i++) {
            if (w > 0 && canMerge(w - 1, i)) {
                int a = w - 1;
                if (anTs[a] != null && anTs[i] != null) {
                    long[] t = anTs[a], p = anPos[a];
                    long lastPos = p[p.length - 1];
                    // always anchor the boundary: the merged segment keeps sub-range fetches across it
                    boolean boundary = true;
                    int extra = 1;
                    long[] nt = Arrays.copyOf(t, t.length + extra + anTs[i].length);
                    long[] np = Arrays.copyOf(p, nt.length);
                    if (boundary) {
                        nt[t.length] = lo[i];
                        np[t.length] = cnt[a];
                    }
                    for (int k = 0; k < anTs[i].length; k++) {
                        nt[t.length + extra + k] = anTs[i][k];
                        np[t.length + extra + k] = cnt[a] + anPos[i][k];
                    }
                    anTs[a] = nt;
                    anPos[a] = np;
                } else if (anTs[a] != null || anTs[i] != null) {
                    anTs[a] = null; // one side has no anchors: whole-segment fetch
                    anPos[a] = null;
                }
                cnt[a] += cnt[i];
                hi[a] = hi[i];
            } else {
                if (w != i) moveSeg(i, w);
                w++;
            }
        }
        int removed = end - w;
        if (removed == 0) return;
        for (int i = end; i < nSeg; i++) moveSeg(i, i - removed);
        for (int i = nSeg - removed; i < nSeg; i++) {
            rows[i] = null;
            excl[i] = null;
            unres[i] = null;
            anTs[i] = null;
            anPos[i] = null;
        }
        nSeg -= removed;
        evictSeg -= removed;
        nRange = 0;
        for (int i = 0; i < nSeg; i++) if (kind[i] == RANGE) rangeIdx[nRange++] = i;
    }

    private void moveSeg(int from, int to) {
        kind[to] = kind[from];
        segPos[to] = segPos[from];
        cnt[to] = cnt[from];
        lo[to] = lo[from];
        hi[to] = hi[from];
        rows[to] = rows[from];
        excl[to] = excl[from];
        unres[to] = unres[from];
        anTs[to] = anTs[from];
        anPos[to] = anPos[from];
    }

    /** Changes the hot budget and evicts down to it (tests, memory pressure). */
    public void setHotBudget(long rows) {
        hotBudget = rows;
        evict();
    }

    /** A new subscription re-sends everything at or above the watermark: drop pending. */
    public void resetPending() {
        pending.clear();
        pendingRows = 0;
        pendingUpdates = false;
    }

    // ---- reading -------------------------------------------------------------------------

    /**
     * Snapshot of what positions [offset, offset + n) need. All cold RANGEs of the page share ONE query over
     * [first fetch lo, last fetch hi) in {@link #execute}; LATE and hot rows come from RAM. Of an evicted RANGE
     * with anchors only the sub-range holding the requested positions is fetched.
     */
    @SuppressWarnings("unchecked")
    public Plan plan(long offset, int n) {
        long end = Math.min(offset + n, size);
        if (offset >= end) return new Plan(List.of());
        int i = Arrays.binarySearch(segPos, 0, nSeg, offset);
        if (i < 0) i = -i - 2;
        List<Item> items = new ArrayList<>();
        long pos = offset;
        while (pos < end) {
            long a = pos - segPos[i];
            long k = Math.min(cnt[i] - a, end - pos);
            if (rows[i] != null) {
                List<Piece> ps = new ArrayList<>(2);
                rows[i].collect((int) a, (int) k, kind[i] == RANGE, ps);
                items.add(new RowsItem(ps));
            } else {
                long fLo = lo[i], fHi = hi[i], base = 0, endPos = cnt[i];
                long[] at = anTs[i], ap = anPos[i];
                if (at != null) {
                    int j = upperBound(ap, ap.length, a) - 1; // last anchor at or before a
                    if (j >= 0) {
                        fLo = at[j];
                        base = ap[j];
                    }
                    int j2 = lowerBound(ap, ap.length, a + k); // first anchor at or after a + k
                    if (j2 < ap.length) {
                        fHi = at[j2];
                        endPos = ap[j2];
                    }
                }
                Set<Object> un = null;
                if (unres[i] != null) {
                    un = new HashSet<>();
                    for (PendingKey pk : pendingOf(i)) un.add(pk.key());
                }
                items.add(new CutItem(lo[i], hi[i], fLo, fHi, endPos - base,
                        excl[i] == null ? null : new HashMap<>((Map<Object, Integer>) excl[i]), un, a - base,
                        a + k - base));
            }
            pos += k;
            i++;
        }
        return new Plan(items);
    }

    /**
     * Rows of a plan: the I/O, touching no index state (call without the lock). Cold RANGEs are fetched with one
     * query, cut to their [lo, hi), minus excluded late rows, and fitted to the frozen count (first
     * {@code count} rows; a null row for each one QuestDB no longer has). {@code extra} / {@code missing} count
     * rows above / below the frozen counts (per segment read, so a page re-reading a segment counts it again).
     */
    public static Page execute(Plan plan, RangeFetcher fetcher, RowOrder order) throws IOException {
        return assemble(plan, fetch(plan, fetcher, order), order);
    }

    /** The one range query of a plan (null when it needs none), rows in total order. */
    public static RowBatch fetch(Plan plan, RangeFetcher fetcher, RowOrder order) throws IOException {
        CutItem first = null, lastCut = null;
        for (Item it : plan.items()) {
            if (it instanceof CutItem c) {
                if (first == null) first = c;
                lastCut = c;
            }
        }
        return first == null ? null : TotalOrder.sorted(fetcher.fetch(first.lo(), lastCut.hi()), order);
    }

    /**
     * The same plan with the exclusions of {@code newer} (a plan taken later) for every cold RANGE both contain.
     * RANGEs that were evicted never change, only their exclusions grow (and adjacent ones may merge, hence the
     * containment test), so rows fetched between the two plans can be fitted exactly (see {@link PageReader}).
     */
    public static Plan withExclusionsOf(Plan plan, Plan newer) {
        List<CutItem> cuts = new ArrayList<>();
        for (Item it : newer.items()) {
            if (it instanceof CutItem c) cuts.add(c);
        }
        List<Item> out = new ArrayList<>(plan.items().size());
        for (Item it : plan.items()) {
            CutItem hit = null;
            if (it instanceof CutItem c) {
                for (CutItem n : cuts) {
                    if (n.segLo() <= c.segLo() && c.segHi() <= n.segHi()) hit = n;
                }
            }
            if (hit != null) {
                CutItem c = (CutItem) it;
                out.add(new CutItem(c.segLo(), c.segHi(), c.lo(), c.hi(), c.count(), hit.excl(), hit.unresolved(),
                        c.a(), c.b()));
            } else {
                out.add(it);
            }
        }
        return new Plan(out);
    }

    /**
     * Pieces of a plan from the rows {@link #fetch} returned: cut to each RANGE, minus exclusions, fitted.
     *
     * <p>Extra rows (more than the frozen count after the known exclusions) are first attributed to the keys of
     * unresolved late upserts of that RANGE and dropped by key, so no counted row shifts. What stays unexplained
     * ({@code unattributed}) cannot be told from a counted row: the segment is served as its frozen-count prefix
     * in total order (trimmed from the end) and counted. That is the least bad choice: the count (and so every
     * later position of the table) never moves, only rows of this one segment after the extra row are shifted
     * by one and its last row falls off, versus guessing a row to drop and shifting unrelated positions.
     */
    public static Page assemble(Plan plan, RowBatch fetched, RowOrder order) {
        List<Piece> out = new ArrayList<>();
        long rows = 0, extraAll = 0, missingAll = 0, unattributedAll = 0;
        for (Item it : plan.items()) {
            if (it instanceof RowsItem r) {
                for (Piece p : r.pieces()) {
                    out.add(p);
                    rows += p.n();
                }
                continue;
            }
            CutItem c = (CutItem) it;
            int ia = lowerBoundTs(fetched, c.lo());
            int ib = lowerBoundTs(fetched, c.hi());
            int a = (int) c.a(), b = (int) c.b();
            int[] kept = null;
            int have = ib - ia;
            if (c.excl() != null) {
                Map<Object, Integer> left = new HashMap<>(c.excl());
                kept = new int[have];
                int k = 0;
                for (int i = ia; i < ib; i++) {
                    Object key = fetched.key(i);
                    Integer cnt = left.get(key);
                    if (cnt != null && cnt > 0) left.put(key, cnt - 1);
                    else kept[k++] = i;
                }
                have = k;
            }
            long cnt = c.count();
            long extra = Math.max(0, have - cnt);
            missingAll += Math.max(0, cnt - have);
            extraAll += extra;
            if (extra > 0 && c.unresolved() != null) {
                if (kept == null) {
                    kept = new int[have];
                    for (int i = 0; i < have; i++) kept[i] = ia + i;
                }
                long toDrop = extra;
                int k = 0;
                for (int i = 0; i < have; i++) { // drop up to `extra` rows carrying an unresolved upsert key
                    if (toDrop > 0 && c.unresolved().contains(fetched.key(kept[i]))) toDrop--;
                    else kept[k++] = kept[i];
                }
                extra = toDrop;
                have = k;
            }
            unattributedAll += extra;
            int len = b - a;
            if (kept == null && have >= b) {
                out.add(new Piece(fetched, null, ia + a, len, true));
            } else {
                int[] idx = new int[len];
                for (int p = 0; p < len; p++) {
                    int q = a + p;
                    idx[p] = q < have ? (kept == null ? ia + q : kept[q]) : -1;
                }
                out.add(new Piece(fetched, idx, 0, len, true));
            }
            rows += len;
        }
        return new Page(out, rows, extraAll, missingAll, unattributedAll);
    }

    /** Adds the extra / missing counts of an executed page to the counters (under the lock). */
    public void recordRead(Page page) {
        lastReadExtra = page.extra();
        extraRows += page.extra();
        missingRows += page.missing();
        unattributedExtra += page.unattributed();
    }

    /** plan + execute + record in one call (single-threaded use and tests). */
    public Page read(long offset, int n, RangeFetcher fetcher) throws IOException {
        Page p = execute(plan(offset, n), fetcher, order);
        recordRead(p);
        return p;
    }

    // ---- state ---------------------------------------------------------------------------

    public long size() {
        return size;
    }

    public long watermark() {
        return w;
    }

    public long settle() {
        return settle;
    }

    /** highest WAL transaction seen on the stream (or counted in history) */
    public long maxSeq() {
        return maxSeq;
    }

    public long hotRows() {
        return hotRows;
    }

    /** rows that arrived after their segment was published (RAM only, never evicted, bounded by maxLateRows) */
    public long lateRows() {
        return lateRows;
    }

    public long extraRows() {
        return extraRows;
    }

    public long missingRows() {
        return missingRows;
    }

    /** extra rows no exclusion or unresolved upsert key explained (a segment served as its prefix) */
    public long unattributedExtra() {
        return unattributedExtra;
    }

    public long lastReadExtra() {
        return lastReadExtra;
    }

    public long pendingRows() {
        return pendingRows;
    }

    public long updatedInPlace() {
        return updatedInPlace;
    }

    /** late upserts seen (each is resolved against the hot copy or {@link KeyProbe}) */
    public long upsertUnknown() {
        return upsertUnknown;
    }

    /** the failure that stops this index ({@code maxLateRows} exceeded), or null */
    public TableFailedException failure() {
        return failed;
    }

    /** number of segments (RANGE and LATE) */
    public int segmentCount() {
        return nSeg;
    }

    /** approximate heap held by the segment metadata arrays (capacity based, excludes hot rows and maps) */
    public long metadataBytes() {
        long perSeg = 1 + 8 * 4 + 8 /*rows*/ + 8 /*excl*/ + 8 /*unres*/ + 8 + 8 /*anchor refs*/ + 4 /*rangeIdx*/;
        long anchors = 0;
        for (int i = 0; i < nSeg; i++) if (anTs[i] != null) anchors += 16L * anTs[i].length + 48;
        return perSeg * kind.length + anchors;
    }

    public Stats stats() {
        return new Stats(size, nSeg, w, settle, pendingRows, hotRows, lateRows, extraRows, missingRows,
                updatedInPlace, upsertUnknown, unattributedExtra, unresolvedKeys, metadataBytes(),
                keys == null ? 0 : keys.size(), keys == null ? 0 : keys.bytes(), keysAnsweredLocally, settleRaises,
                progressTxn, maxSeq, settleLowers, maxTs);
    }
}
