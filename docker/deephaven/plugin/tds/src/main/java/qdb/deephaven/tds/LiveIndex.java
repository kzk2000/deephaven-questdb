package qdb.deephaven.tds;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * Position index of one live QuestDB table for a Deephaven TableDataService (Java port of
 * {@code qdb_hybrid_core.LiveIndex}). No Deephaven or QuestDB types: rows are {@link RowBatch}es supplied by
 * the integration layer.
 *
 * <p>Positions 0..size-1 are a sequence of segments, never reordered, never shrunk:
 * <ul>
 * <li>RANGE: rows with lo &lt;= ts &lt; hi that existed when the segment was published, exactly {@code count} of
 *     them, in {@link TotalOrder}. Hot (in RAM, up to {@code hotBudgetRows}) or re-read from QuestDB by one
 *     range query and fitted: trimmed to {@code count} / padded with null rows, minus the late rows excluded by
 *     key.</li>
 * <li>LATE: rows that arrived after their RANGE was published (ts below the watermark W), appended at the end in
 *     total order per batch, kept in RAM. A late INSERT/SNAPSHOT row is excluded by key from its RANGE, so a
 *     re-read never displaces a counted row. Updates (op 1) and upserts (op 2) are appended as change-log rows;
 *     {@code last_by(keys)} gives current values.</li>
 * </ul>
 *
 * <p>Fold (settle 0 default): {@link #push} sorts the batch into the total order, rows with ts below the
 * watermark become LATE, the rest wait in pending, then {@code fold(now)} moves W to {@code now - settle}
 * (aligned) and publishes the pending rows below it by extending the last RANGE (or starting a new one). With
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
 * <p>Ticks: all timestamps are in the table's ticks (ns for TIMESTAMP_NS); the config says how large a
 * microsecond-aligned boundary, a segment and the settle are in those ticks.
 */
public final class LiveIndex {

    /** Configuration; fields have the defaults documented, set what you need. */
    public static final class Config {
        public final RowOrder order;
        public final long w0, f0;
        public final HistoryIndex.Bounds history;
        /** wait before rows below now are published; 0 = fold at once. Default 0. */
        public long settleTicks = 0;
        /** watermark alignment in ticks (default 1000 = 1 us in ns) */
        public long alignTicks = 1000;
        /** a growing RANGE is extended until it spans this many ticks (default 1 s in ns) */
        public long segmentTicks = 1_000_000_000L;
        /** hot rows kept in RAM before the oldest RANGEs are evicted (default 1,000,000) */
        public long hotBudgetRows = 1_000_000;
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
         * @param w0 first live watermark: the subscription's SINCE (history below it is in {@code history})
         * @param f0 applied transaction history was counted at: pushed rows with ts &lt; w0 and seq &lt;= f0
         *     are already in history and are dropped
         */
        public Config(RowOrder order, long w0, long f0, HistoryIndex.Bounds history) {
            this.order = order;
            this.w0 = w0;
            this.f0 = f0;
            this.history = history;
        }
    }

    /** Counters ({@link #stats()}). */
    public record Stats(
            long size, int segments, long watermark, long settle, long pendingRows, long hotRows, long lateRows,
            long extraRows, long missingRows, long updatedInPlace, long upsertUnknown) {}

    /** What a page needs, captured under the caller's lock (references to immutable rows, copied exclusions). */
    public record Plan(List<Item> items) {}

    public sealed interface Item permits RowsItem, CutItem {}

    /** rows served from RAM */
    public record RowsItem(List<Piece> pieces) implements Item {}

    /** positions [a, b) of the RANGE [lo, hi) holding {@code count} rows, minus {@code excl} (key -> n) */
    public record CutItem(long lo, long hi, long count, Map<Object, Integer> excl, long a, long b)
            implements Item {}

    private static final int RANGE = 0, LATE = 1;

    private static final class Segment {
        final int kind;
        long pos, count, lo, hi;
        Map<Object, Integer> excl; // late inserts inside [lo, hi), removed on re-read
        Chunks rows; // LATE: the rows; RANGE: hot rows while cached (null when evicted)

        Segment(int kind, long count, long lo, long hi, Chunks rows) {
            this.kind = kind;
            this.count = count;
            this.lo = lo;
            this.hi = hi;
            this.rows = rows;
        }
    }

    private final RowOrder order;
    private final long w0, f0;
    private final long alignTicks, segmentTicks;
    private long hotBudget;
    private final boolean adaptive;
    private final long minSettle, maxSettle, settleWindow;
    private final double settleQuantile;
    private final int samplesPerBatch, maxSamples;

    private final ArrayList<Segment> segments = new ArrayList<>();
    private long[] segPos = new long[16];
    private final ArrayList<Segment> ranges = new ArrayList<>();
    private long[] rangeLo = new long[16];
    private int evictCursor;

    private long size, w, settle;
    private final ArrayList<RowBatch> pending = new ArrayList<>();
    private boolean pendingUpdates;
    private long pendingRows, hotRows, lateRows, extraRows, missingRows, updatedInPlace, upsertUnknown;
    private long maxSeq;
    private long lastReadExtra;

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
        hotBudget = c.hotBudgetRows;
        adaptive = c.adaptive;
        minSettle = c.minSettle < 0 ? c.settleTicks : c.minSettle;
        maxSettle = c.maxSettle < 0 ? 20 * c.settleTicks : c.maxSettle;
        settleQuantile = c.settleQuantile;
        settleWindow = c.settleWindow;
        samplesPerBatch = c.samplesPerBatch;
        maxSamples = c.maxSamples;
        maxSeq = c.f0;
        long[] b = c.history.bounds(), cum = c.history.cum();
        for (int k = 0; k + 1 < cum.length; k++) {
            long n = cum[k + 1] - cum[k];
            if (n > 0) append(new Segment(RANGE, n, b[k], b[k + 1], null));
        }
    }

    // ---- building ------------------------------------------------------------------------

    private void append(Segment s) {
        s.pos = size;
        if (segments.size() == segPos.length) segPos = Arrays.copyOf(segPos, segPos.length * 2);
        segPos[segments.size()] = s.pos;
        segments.add(s);
        if (s.kind == RANGE) {
            if (ranges.size() == rangeLo.length) rangeLo = Arrays.copyOf(rangeLo, rangeLo.length * 2);
            rangeLo[ranges.size()] = s.lo;
            ranges.add(s);
        }
        size += s.count;
    }

    private Segment rangeOf(long ts) {
        int n = ranges.size();
        int i = upperBound(rangeLo, n, ts) - 1;
        if (i >= 0) {
            Segment s = ranges.get(i);
            if (s.lo <= ts && ts < s.hi) return s;
        }
        return null;
    }

    /** first index in a[0..n) with a[i] > v */
    private static int upperBound(long[] a, int n, long v) {
        int lo = 0, hi = n;
        while (lo < hi) {
            int m = (lo + hi) >>> 1;
            if (a[m] <= v) lo = m + 1;
            else hi = m;
        }
        return lo;
    }

    /** first row of a (ts ordered) batch with ts >= t */
    private static int lowerBoundTs(RowBatch b, long t) {
        int lo = 0, hi = b.size();
        while (lo < hi) {
            int m = (lo + hi) >>> 1;
            if (b.ts(m) < t) lo = m + 1;
            else hi = m;
        }
        return lo;
    }

    /**
     * One pushed batch (qdb.pubsub rows incl. snapshot rows), received at {@code receivedTicks} (default: now).
     * Returns true when the size grew (call the size listener outside the lock).
     */
    public boolean push(RowBatch batch, long nowTicks) {
        return push(batch, nowTicks, nowTicks);
    }

    public boolean push(RowBatch batch, long nowTicks, long receivedTicks) {
        boolean grew = false;
        int n = batch.size();
        if (n > 0) {
            boolean updates = false;
            long m = -1;
            for (int i = 0; i < n; i++) {
                long s = batch.seq(i);
                if (s > m) m = s;
                int op = batch.op(i);
                if (op == Op.UPDATE || op == Op.UPSERT) updates = true;
            }
            if (m > maxSeq) maxSeq = m;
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
                    grew = true;
                    for (int i = 0; i < nl; i++) {
                        int op = below.op(i);
                        if (op == Op.INSERT || op == Op.SNAPSHOT) {
                            Segment seg = rangeOf(below.ts(i));
                            if (seg != null) {
                                if (seg.excl == null) seg.excl = new HashMap<>();
                                seg.excl.merge(below.key(i), 1, Integer::sum);
                            }
                        } else if (op == Op.UPDATE) {
                            updatedInPlace++;
                        } else if (op == Op.UPSERT) {
                            // TODO(upsert): op 2 does not say whether the key is new. A key older than the
                            // dedup window may be a brand new row inside a published RANGE: it is appended
                            // here without exclusion, so a re-read of that RANGE sees one row more than its
                            // count (extra_rows, trimmed from the end). Resolve by asking QuestDB for the
                            // key (SELECT 1 ... WHERE keys) off the lock, then exclude like an insert.
                            upsertUnknown++;
                        }
                    }
                    lateRows += nl;
                    Segment last = segments.isEmpty() ? null : segments.getLast();
                    if (last != null && last.kind == LATE) {
                        last.rows.add(below);
                        last.count += nl;
                        size += nl;
                    } else {
                        Chunks c = new Chunks();
                        c.add(below);
                        append(new Segment(LATE, nl, 0, 0, c));
                    }
                }
            }
            if (above != null) {
                pending.add(above);
                pendingRows += above.size();
                pendingUpdates |= updates;
            }
        }
        return fold(nowTicks) | grew;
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
        long wNew = nowTicks - settle;
        wNew -= Math.floorMod(wNew, alignTicks);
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
        long lo = w;
        w = wNew;
        Segment last = segments.isEmpty() ? null : segments.getLast();
        boolean mergeable = last != null && last.kind == RANGE && last.hi == lo && wNew - last.lo < segmentTicks;
        if (folded == null || folded.size() == 0) {
            if (mergeable) last.hi = wNew; // extend over the empty interval: no positions change
            return false;
        }
        int n = folded.size();
        if (mergeable && last.rows != null) {
            last.hi = wNew;
            last.rows.add(folded); // later timestamps than every hot row: total order kept
            last.count += n;
            size += n;
        } else {
            Chunks c = new Chunks();
            c.add(folded);
            append(new Segment(RANGE, n, lo, wNew, c));
        }
        hotRows += n;
        evict();
        return true;
    }

    private void evict() {
        if (hotRows <= hotBudget) return;
        Segment tail = segments.isEmpty() ? null : segments.getLast();
        while (evictCursor < ranges.size()) { // oldest first; never the segment still growing
            Segment s = ranges.get(evictCursor);
            if (s == tail) return;
            evictCursor++;
            if (s.rows != null) {
                hotRows -= s.count;
                s.rows = null;
                if (hotRows <= hotBudget) return;
            }
        }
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
     * [first lo, last hi) in {@link #execute}; LATE and hot rows come from RAM.
     */
    public Plan plan(long offset, int n) {
        long end = Math.min(offset + n, size);
        if (offset >= end) return new Plan(List.of());
        int i = Arrays.binarySearch(segPos, 0, segments.size(), offset);
        if (i < 0) i = -i - 2;
        List<Item> items = new ArrayList<>();
        long pos = offset;
        while (pos < end) {
            Segment s = segments.get(i);
            long lo = pos - s.pos;
            long k = Math.min(s.count - lo, end - pos);
            if (s.rows != null) {
                List<Piece> ps = new ArrayList<>(2);
                s.rows.collect((int) lo, (int) k, s.kind == RANGE, ps);
                items.add(new RowsItem(ps));
            } else {
                items.add(new CutItem(s.lo, s.hi, s.count, s.excl == null ? null : new HashMap<>(s.excl), lo, lo + k));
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
     * RANGEs that were evicted never change, only their exclusions grow, so rows fetched between the two plans
     * can be fitted exactly (see {@link PageReader}).
     */
    public static Plan withExclusionsOf(Plan plan, Plan newer) {
        Map<Long, Map<Object, Integer>> byLo = new HashMap<>();
        for (Item it : newer.items()) {
            if (it instanceof CutItem c && c.excl() != null) byLo.put(c.lo(), c.excl());
        }
        List<Item> out = new ArrayList<>(plan.items().size());
        for (Item it : plan.items()) {
            if (it instanceof CutItem c && byLo.containsKey(c.lo())) {
                out.add(new CutItem(c.lo(), c.hi(), c.count(), byLo.get(c.lo()), c.a(), c.b()));
            } else {
                out.add(it);
            }
        }
        return new Plan(out);
    }

    /** Pieces of a plan from the rows {@link #fetch} returned: cut to each RANGE, minus exclusions, fitted. */
    public static Page assemble(Plan plan, RowBatch fetched, RowOrder order) {
        List<Piece> out = new ArrayList<>();
        long rows = 0, extraAll = 0, missingAll = 0;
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
            extraAll += Math.max(0, have - cnt);
            missingAll += Math.max(0, cnt - have);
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
        return new Page(out, rows, extraAll, missingAll);
    }

    /** Adds the extra / missing counts of an executed page to the counters (under the lock). */
    public void recordRead(Page page) {
        lastReadExtra = page.extra();
        extraRows += page.extra();
        missingRows += page.missing();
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

    public long lateRows() {
        return lateRows;
    }

    public long extraRows() {
        return extraRows;
    }

    public long missingRows() {
        return missingRows;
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

    public long upsertUnknown() {
        return upsertUnknown;
    }

    public Stats stats() {
        return new Stats(size, segments.size(), w, settle, pendingRows, hotRows, lateRows, extraRows, missingRows,
                updatedInPlace, upsertUnknown);
    }
}
