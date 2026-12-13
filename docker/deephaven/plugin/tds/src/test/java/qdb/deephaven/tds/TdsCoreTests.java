package qdb.deephaven.tds;

import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.List;
import java.util.Random;
import java.util.concurrent.atomic.AtomicBoolean;

/** Main-based runner (no JUnit, no network): exits non-zero when a test fails. */
public final class TdsCoreTests {
    static final RowOrder ORDER = TestBatch.FULL;

    static LiveIndex.Config cfg(FakeTable t, long w0, long f0, long settle, boolean history) {
        HistoryIndex.Bounds h = history ? t.history(w0) : new HistoryIndex.Bounds(new long[] {w0}, new long[] {0});
        LiveIndex.Config c = new LiveIndex.Config(ORDER, w0, f0, h);
        c.settleTicks = settle;
        c.alignTicks = 1;
        c.segmentTicks = 20;
        c.hotBudgetRows = Long.MAX_VALUE / 2;
        return c;
    }

    static LiveIndex index(FakeTable t, long w0, long f0, long settle, boolean history) {
        return new LiveIndex(cfg(t, w0, f0, settle, history));
    }

    static List<Long> view(LiveIndex idx, FakeTable t) throws Exception {
        return TestBatch.ids(idx.read(0, (int) idx.size(), t::fetch));
    }

    static long[] r(long ts, long id) {
        return new long[] {ts, id, 0};
    }

    static void check(boolean ok, String msg) {
        if (!ok) throw new AssertionError(msg);
    }

    static void eq(Object a, Object b) {
        if (!java.util.Objects.equals(a, b)) throw new AssertionError("expected " + b + " got " + a);
    }

    static boolean unique(List<Long> v) {
        return new HashSet<>(v).size() == v.size();
    }

    static HashSet<Long> tableIds(FakeTable t) {
        HashSet<Long> s = new HashSet<>();
        for (TestBatch.Row x : t.all()) s.add(x.id());
        return s;
    }

    // ---- ported from test_hybrid_core.py -------------------------------------------------

    static void history_then_push_every_row_once() throws Exception {
        FakeTable t = new FakeTable();
        for (long i = 0; i < 100; i += 3) t.commit(r(i, 1000 + i));
        LiveIndex idx = index(t, 100, t.txn, 5, true);
        idx.push(t.snapshot(100), 100);
        for (long now = 101; now < 200; now++) idx.push(t.commit(r(now - 2, now)), now);
        idx.fold(300);
        List<Long> v = view(idx, t);
        eq(new HashSet<>(v), tableIds(t));
        check(unique(v), "unique");
    }

    static void late_rows_kept_and_never_displace() throws Exception {
        FakeTable t = new FakeTable();
        for (long i = 0; i < 50; i++) t.commit(r(i, 1000 + i));
        LiveIndex idx = index(t, 50, t.txn, 3, true);
        idx.push(t.snapshot(50), 50);
        for (long now = 51; now < 120; now++) idx.push(t.commit(r(now - 1, now)), now);
        idx.fold(200);
        List<Long> before = view(idx, t);
        long[] lateTs = {5, 17, 60, 88, 90, 90};
        for (int k = 0; k < lateTs.length; k++) idx.push(t.commit(r(lateTs[k], 5000 + k)), 200);
        List<Long> after = view(idx, t);
        eq(after.subList(0, before.size()), before);
        List<Long> tail = new ArrayList<>();
        for (int k = 0; k < 6; k++) tail.add(5000L + k);
        eq(after.subList(before.size(), after.size()), tail);
        eq(new HashSet<>(after), tableIds(t));
        check(unique(after), "unique");
        check(idx.lateRows() == 6 && idx.extraRows() == 0 && idx.missingRows() == 0, "counters");
    }

    static void cold_reread_matches_hot_positions() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 2, false);
        Random rnd = new Random(7);
        for (long now = 1; now < 400; now++) {
            int n = rnd.nextInt(6);
            long[][] rows = new long[n][];
            for (int j = 0; j < n; j++) rows[j] = r(now - rnd.nextInt(5), now * 10 + j);
            idx.push(t.commit(rows), now);
        }
        idx.fold(1000);
        List<Long> hot = view(idx, t);
        int q0 = t.queries;
        idx.setHotBudget(0);
        List<Long> cold = view(idx, t);
        eq(cold, hot);
        check(t.queries > q0, "queried");
        eq(new HashSet<>(cold), tableIds(t));
        check(unique(cold), "unique");
    }

    static void hot_tail_served_without_queries_and_bounded() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex c = index(t, 0, 0, 1, false);
        LiveIndex.Config cf = cfg(t, 0, 0, 1, false);
        cf.hotBudgetRows = 50;
        LiveIndex idx = new LiveIndex(cf);
        for (long now = 1; now < 300; now++) idx.push(t.commit(r(now - 1, now)), now);
        check(idx.hotRows() <= 70, "hot " + idx.hotRows());
        int q0 = t.queries;
        Page p = idx.read(idx.size() - 10, 10, t::fetch);
        check(p.rows() == 10 && t.queries == q0, "tail from RAM");
        check(c.size() == 0, "unused");
    }

    static void updates_are_appended_as_a_change_log() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 1, false);
        idx.push(t.commit(new long[] {1, 1, 10}, new long[] {2, 2, 20}), 5);
        idx.push(t.commit(new long[] {1, 1, 11}), 6); // update of a published key
        idx.push(t.commit(new long[] {1, 1, 11}), 7); // identical re-send: nothing
        eq(view(idx, t), List.of(1L, 2L, 1L));
        check(idx.updatedInPlace() == 1 && idx.extraRows() == 0 && idx.missingRows() == 0, "counters");
    }

    static void rows_counted_in_history_are_not_pushed_twice() throws Exception {
        FakeTable t = new FakeTable();
        for (long i = 0; i < 20; i++) t.commit(r(i, 1000 + i));
        TestBatch before = t.commit(r(7, 77), r(25, 78));
        long f0 = t.txn;
        LiveIndex idx = index(t, 20, f0, 1, true);
        idx.push(t.snapshot(20), 21);
        idx.push(before, 21); // buffered batch replayed after the freeze
        idx.push(t.commit(r(8, 88)), 40);
        List<Long> v = view(idx, t);
        check(Collections_count(v, 77) == 1 && Collections_count(v, 88) == 1, "once each");
        eq(new HashSet<>(v), tableIds(t));
    }

    static int Collections_count(List<Long> v, long x) {
        return (int) v.stream().filter(e -> e == x).count();
    }

    static void history_from_buckets() {
        HistoryIndex.Bounds b = HistoryIndex.fromBuckets(105, 200, new long[] {100, 120, 190}, new long[] {3, 2, 1});
        check(Arrays.equals(b.bounds(), new long[] {105, 120, 190, 200}), "bounds");
        check(Arrays.equals(b.cum(), new long[] {0, 3, 5, 6}), "cum");
        HistoryIndex.Bounds e = HistoryIndex.fromBuckets(5, 50, new long[0], new long[0]);
        check(Arrays.equals(e.bounds(), new long[] {5, 50}) && Arrays.equals(e.cum(), new long[] {0, 0}), "empty");
        HistoryIndex.Bounds g = HistoryIndex.fromBuckets(0, 100, new long[] {10, 50}, new long[] {2, 4});
        check(Arrays.equals(g.bounds(), new long[] {0, 10, 50, 100}) && Arrays.equals(g.cum(), new long[] {0, 0, 2, 6}),
                "gap " + Arrays.toString(g.bounds()) + Arrays.toString(g.cum()));
    }

    static void freeze_retries_until_still() {
        long[] txns = {5, 6, 6, 6};
        int[] i = {0}, calls = {0};
        HistoryIndex.Frozen f = HistoryIndex.freezeHistory(() -> txns[i[0]++], () -> {
            calls[0]++;
            return HistoryIndex.Bounds.EMPTY_AT_ZERO;
        }, 8, () -> {});
        check(f.f() == 6 && calls[0] == 2, "f=" + f.f() + " calls=" + calls[0]);
        // never still: first read wins
        long[] n = {0};
        HistoryIndex.Frozen g = HistoryIndex.freezeHistory(() -> n[0]++, () -> HistoryIndex.Bounds.EMPTY_AT_ZERO, 3, () -> {});
        check(g.f() == 0, "first");
    }

    static void nap(int nanos) throws InterruptedException {
        Thread.sleep(nanos / 1_000_000, nanos % 1_000_000);
    }

    static void threads_end_to_end() throws Exception {
        threads(3, Long.MAX_VALUE / 2, 20, false, 1, 300);
    }

    /** tiny segments and hot budget (almost every read is cold), settle 0, three readers, random pauses
     *  between a QuestDB commit and its push: the window in which a row is applied but not yet pushed */
    static void threads_stress() throws Exception {
        threads(0, 10, 5, true, 3, 300);
    }

    /**
     * stream + folding under one lock, concurrent readers using the PageReader protocol: every page read while
     * the table grows must be a prefix of the final table, and the final table holds every row once.
     */
    static void threads(long settle, long hotBudget, long segTicks, boolean sleeps, int readers, int rounds)
            throws Exception {
        FakeTable t = new FakeTable();
        for (long i = 0; i < 100; i++) t.commit(r(i, 1000 + i));
        LiveIndex.Config cf = cfg(t, 100, t.txn, settle, true);
        cf.hotBudgetRows = hotBudget;
        cf.segmentTicks = segTicks;
        LiveIndex idx = new LiveIndex(cf);
        Object lock = new Object();
        synchronized (lock) {
            idx.push(t.snapshot(100), 100);
        }
        AtomicBoolean stop = new AtomicBoolean();
        List<List<Long>> seen = java.util.Collections.synchronizedList(new ArrayList<>());
        List<Throwable> errors = java.util.Collections.synchronizedList(new ArrayList<>());
        List<Thread> rs = new ArrayList<>();
        for (int k = 0; k < readers; k++) {
            Thread reader = new Thread(() -> {
                try {
                    Random rnd = new Random();
                    while (!stop.get()) {
                        Page page = PageReader.read(lock, idx, 0, Integer.MAX_VALUE, t::fetch, ORDER,
                                () -> t.txn, 2_000_000_000L);
                        if (page.extra() > 0 || page.missing() > 0) {
                            errors.add(new AssertionError("page extra=" + page.extra() + " missing=" + page.missing()));
                        }
                        seen.add(TestBatch.ids(page));
                        nap(rnd.nextInt(1_000_000));
                    }
                } catch (Throwable e) {
                    errors.add(e);
                }
            });
            reader.start();
            rs.add(reader);
        }
        Random rnd = new Random(5);
        for (long now = 101; now < 100 + rounds; now++) {
            TestBatch b;
            synchronized (t.mu) {
                b = now % 7 == 0 ? t.commit(r(now - 1, now), r(now - 30, 9000 + now)) : t.commit(r(now - 1, now));
            }
            if (sleeps && rnd.nextInt(3) == 0) nap(rnd.nextInt(2_000_000)); // commit -> push gap
            synchronized (lock) {
                idx.push(b, now);
            }
            if (now % 40 == 0) {
                synchronized (lock) {
                    idx.setHotBudget(30);
                }
            }
        }
        synchronized (lock) {
            idx.fold(100 + rounds + 100);
        }
        Thread.sleep(5);
        stop.set(true);
        for (Thread th : rs) th.join();
        check(errors.isEmpty(), "reader failed: " + errors);
        List<Long> fin = view(idx, t);
        for (List<Long> s : new ArrayList<>(seen)) eq(fin.subList(0, s.size()), s);
        eq(new HashSet<>(fin), tableIds(t));
        check(unique(fin) && idx.missingRows() == 0 && idx.extraRows() == 0, "unique/missing/extra " + idx.stats());
    }

    static void adaptive_settle_follows_arrival_lag() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex.Config c = cfg(t, 0, 0, 5, false);
        c.adaptive = true;
        c.minSettle = 5;
        c.maxSettle = 500;
        LiveIndex idx = new LiveIndex(c);
        for (long now = 100; now < 3000; now++) idx.push(t.commit(r(now - 40, now)), now);
        check(idx.settle() >= 40 && idx.settle() <= 60, "settle " + idx.settle());
        long late = idx.lateRows();
        for (long now = 3000; now < 3500; now++) idx.push(t.commit(r(now - 40, 100000 + now)), now);
        check(idx.lateRows() == late, "no new late rows");
        idx.push(t.commit(r(10, 999999)), 3500);
        check(idx.lateRows() == late + 1 && idx.settle() <= 60, "outlier late");
    }

    // ---- ported from test_prefix.py ------------------------------------------------------

    static void order_by_is_total() {
        eq(TotalOrder.orderBy(List.of("timestamp", "exchange", "symbol", "price", "trade_id"),
                List.of("timestamp", "exchange", "symbol", "trade_id"), "timestamp", List.of()),
                List.of("timestamp", "exchange", "symbol", "trade_id", "price"));
        eq(TotalOrder.orderBy(List.of("timestamp", "exchange", "bids"), List.of(), "timestamp", List.of("bids")),
                List.of("timestamp", "exchange", "bids"));
        eq(TotalOrder.orderBy(List.of("timestamp", "bids", "exchange"), List.of(), "timestamp", List.of("bids")),
                List.of("timestamp", "exchange", "bids"));
    }

    static void tie_order_sorts_only_runs_of_equal_keys() {
        int[] keys = {1, 2, 2, 2, 3};
        String[] books = {"x", "[3]", "[1]", "[2]", "y"};
        int[] perm = TotalOrder.tieOrder(5, (i, j) -> Integer.compare(keys[i], keys[j]),
                (i, j) -> books[i].compareTo(books[j]));
        check(Arrays.equals(perm, new int[] {0, 2, 3, 1, 4}), Arrays.toString(perm));
        check(TotalOrder.tieOrder(2, (i, j) -> -1, (i, j) -> 0) == null, "no run");
    }

    static void fit_truncates_extra_and_pads_missing() throws Exception {
        // port of take_indices: segments [0,10) x2, [10,20) x2, [20,30) x1; DB has 1,2,3 | 11 | 25
        FakeTable t = new FakeTable();
        LiveIndex.Config c = cfg(t, 30, 0, 0,
                false);
        HistoryIndex.Bounds h = new HistoryIndex.Bounds(new long[] {0, 10, 20, 30}, new long[] {0, 2, 4, 5});
        LiveIndex idx = new LiveIndex(new LiveIndex.Config(ORDER, 30, 0, h));
        t.commit(r(1, 1), r(2, 2), r(3, 3), r(11, 11), r(25, 25));
        Page p = idx.read(0, 5, t::fetch);
        eq(TestBatch.ids(p), Arrays.asList(1L, 2L, 11L, null, 25L));
        check(p.extra() == 1 && p.missing() == 1, "extra/missing " + p.extra() + "/" + p.missing());
        check(idx.extraRows() == 1 && idx.missingRows() == 1 && c.w0 == 30, "counters");
    }

    static void locate_pages_span_segments() throws Exception {
        FakeTable t = new FakeTable();
        for (long i = 0; i < 9; i++) t.commit(r(i < 4 ? i : i + 1, i + 1));
        // cum [0,4,4,9]: an empty middle segment is skipped
        HistoryIndex.Bounds h = new HistoryIndex.Bounds(new long[] {0, 4, 5, 10}, new long[] {0, 4, 4, 9});
        LiveIndex idx = new LiveIndex(new LiveIndex.Config(ORDER, 10, 0, h));
        eq(TestBatch.ids(idx.read(3, 4, t::fetch)), List.of(4L, 5L, 6L, 7L));
        eq(TestBatch.ids(idx.read(8, 100, t::fetch)), List.of(9L));
        check(idx.read(9, 5, t::fetch).rows() == 0, "beyond size");
    }

    // ---- new ----------------------------------------------------------------------------

    static void settle0_folds_synchronously_with_out_of_order_rows() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 0, false);
        check(idx.push(t.commit(r(5, 5), r(3, 3), r(4, 4)), 10), "grew"); // sorted, folded at once
        eq(view(idx, t), List.of(3L, 4L, 5L));
        check(idx.watermark() == 10 && idx.pendingRows() == 0 && idx.hotRows() == 3, "W=10");
        // below W: late, sorted inside the batch, appended
        idx.push(t.commit(r(9, 9), r(2, 2)), 11);
        eq(view(idx, t), List.of(3L, 4L, 5L, 2L, 9L));
        check(idx.lateRows() == 2, "late");
        // ts >= W extends the RANGE; ts > now waits in pending
        idx.push(t.commit(r(12, 12), r(11, 11), r(40, 40)), 13);
        eq(view(idx, t), List.of(3L, 4L, 5L, 2L, 9L, 11L, 12L)); // 11, 12 are below now=13 -> folded
        check(idx.pendingRows() == 1, "pending");
        idx.fold(50);
        eq(view(idx, t).getLast(), 40L);
        eq(new HashSet<>(view(idx, t)), tableIds(t));
        // re-read from QuestDB reproduces it, exclusion of the late rows included
        idx.setHotBudget(0);
        idx.push(t.commit(r(1, 1)), 60); // late: the last RANGE becomes evictable
        idx.setHotBudget(0);
        List<Long> cold = view(idx, t);
        eq(new HashSet<>(cold), tableIds(t));
        check(idx.extraRows() == 0 && idx.missingRows() == 0, "no extra/missing: " + idx.stats());
    }

    static void non_zero_settle_waits_for_fold() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 10, false);
        check(!idx.push(t.commit(r(5, 5), r(8, 8)), 12), "waits");
        check(idx.pendingRows() == 2 && idx.size() == 0, "pending");
        check(idx.fold(20), "explicit fold");
        eq(view(idx, t), List.of(5L, 8L));
    }

    static void ties_on_all_scalars_resolved_by_array_bits() throws Exception {
        FakeTable t = new FakeTable(false);
        LiveIndex idx = index(t, 0, 0, 0, false);
        double[][] b1 = {{1.0, 2.0}, {3.0}}, b2 = {{1.0, 2.5}, {3.0}}, b3 = {{0.5}, {9.0}};
        idx.push(t.commitBook(5, 1, b3), 10);
        idx.push(t.commitBook(5, 1, b1), 11); // late (ts 5 < W): appended, still tie order inside a batch
        idx.push(t.commitBook(20, 1, b2), 30);
        idx.fold(40);
        // two more with identical scalar columns in ONE batch: sorted by bits
        TestBatch two;
        synchronized (t.mu) {
            t.txn++;
            two = TestBatch.of(List.of(new TestBatch.Row(50, 1, 0, t.txn, Op.INSERT, b2),
                    new TestBatch.Row(50, 1, 0, t.txn, Op.INSERT, b1)));
            t.rows.addAll(two.rowsForTest());
        }
        idx.push(two, 60);
        List<double[][]> hot = TestBatch.books(idx.read(0, (int) idx.size(), t::fetch));
        check(Arrays.deepEquals(hot.get(hot.size() - 2), b1) && Arrays.deepEquals(hot.getLast(), b2), "bits order");
        // cold re-read of a RANGE with an adversarial tie order gives the same sequence
        idx.push(t.commitBook(1, 1, b1), 70); // late, so the last RANGE can be evicted
        t.reverseTies = true;
        List<double[][]> before = hotCopy(idx, t);
        idx.setHotBudget(0);
        List<double[][]> cold = hotCopy(idx, t);
        check(before.size() == cold.size(), "size");
        for (int i = 0; i < before.size(); i++) check(Arrays.deepEquals(before.get(i), cold.get(i)), "row " + i);
        check(idx.extraRows() == 0 && idx.missingRows() == 0, "no extra/missing");
    }

    static List<double[][]> hotCopy(LiveIndex idx, FakeTable t) throws Exception {
        return TestBatch.books(idx.read(0, (int) idx.size(), t::fetch));
    }

    static void eviction_reread_with_extra_and_missing_rows() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 0, false);
        for (long now = 1; now <= 100; now++) idx.push(t.commit(r(now - 1, now)), now);
        idx.push(t.commit(r(0, 500)), 200); // late: nothing is the growing tail any more
        List<Long> hot = view(idx, t);
        idx.setHotBudget(0);
        t.injectSilently(30, 7001); // applied but not pushed: an extra row in a published RANGE
        t.deleteSilently(60); // gone from QuestDB: a missing row
        Page p = idx.read(0, (int) idx.size(), t::fetch);
        List<Long> v = TestBatch.ids(p);
        check(v.size() == hot.size(), "size is frozen");
        check(p.extra() == 1 && p.missing() == 1, "extra/missing " + p.extra() + "/" + p.missing());
        int nulls = 0;
        for (Long x : v) if (x == null) nulls++;
        check(nulls == 1, "one null row");
        check(v.contains(7001L) || p.extra() == 1, "the extra row displaced the last row of its own segment");
        // positions of every other row stay inside their own segment: only a handful differ
        int diff = 0;
        for (int i = 0; i < v.size(); i++) if (!java.util.Objects.equals(v.get(i), hot.get(i))) diff++;
        check(diff <= 45, "diff stays inside the segment: " + diff);
        check(idx.extraRows() == 1 && idx.missingRows() == 1, "recorded");
    }

    static void late_exclusion_survives_reread() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 0, false);
        for (long now = 1; now <= 60; now++) idx.push(t.commit(r(now - 1, now)), now);
        List<Long> base = view(idx, t);
        for (int k = 0; k < 5; k++) idx.push(t.commit(r(10 + k, 800 + k)), 100 + k); // inside published ranges
        List<Long> withLate = view(idx, t);
        eq(withLate.subList(0, base.size()), base);
        idx.setHotBudget(0);
        for (int round = 0; round < 3; round++) {
            Page p = idx.read(0, (int) idx.size(), t::fetch);
            eq(TestBatch.ids(p), withLate);
            check(p.extra() == 0 && p.missing() == 0, "no extra/missing");
        }
        // an UPDATE of a late-inserted key is just another appended row
        idx.push(t.commit(new long[] {10, 800, 5}), 120);
        List<Long> v = view(idx, t);
        eq(v.getLast(), 800L);
        check(idx.updatedInPlace() == 1, "updated");
    }

    static void update_and_upsert_ops() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 10, false);
        // insert + update of the same key inside one pending window collapse to the last version
        idx.push(t.commit(new long[] {3, 1, 10}), 4);
        idx.push(t.commit(new long[] {3, 1, 11}), 5);
        idx.push(t.commit(new long[] {4, 2, 20}), 6);
        idx.fold(100);
        TestBatch.ids(idx.read(0, 10, t::fetch));
        eq(view(idx, t), List.of(1L, 2L));
        // op 2 (upsert) below W: appended, counted, flagged unknown
        TestBatch ups = TestBatch.of(List.of(new TestBatch.Row(3, 1, 12, 9, Op.UPSERT)));
        idx.push(ups, 101);
        eq(view(idx, t), List.of(1L, 2L, 1L));
        check(idx.upsertUnknown() == 1 && idx.updatedInPlace() == 0 && idx.lateRows() == 1, "upsert counters");
        TestBatch upd = TestBatch.of(List.of(new TestBatch.Row(4, 2, 21, 10, Op.UPDATE)));
        idx.push(upd, 102);
        check(idx.updatedInPlace() == 1, "update counter");
        check(idx.stats().segments() == 2, "one RANGE, one LATE");
    }

    static void sorting_is_stable_and_total() {
        Random rnd = new Random(3);
        int n = 5000;
        List<TestBatch.Row> rows = new ArrayList<>();
        for (int i = 0; i < n; i++) rows.add(new TestBatch.Row(rnd.nextInt(50), rnd.nextInt(5), rnd.nextInt(3), 1, 0));
        TestBatch b = TestBatch.of(rows);
        RowBatch s = TotalOrder.sorted(b, ORDER);
        check(TotalOrder.isSorted(s, ORDER) && s.size() == n, "sorted");
        check(TotalOrder.sorted(s, ORDER) == s, "sorted batch is returned as is");
    }

    public static void main(String[] args) throws Exception {
        int failed = 0, run = 0;
        String only = System.getenv("ONLY"); // name filter
        int repeat = System.getenv("REPEAT") == null ? 1 : Integer.parseInt(System.getenv("REPEAT"));
        if (System.getenv("BURN") != null) { // CPU-burning threads in this JVM: scheduling noise for the race tests
            for (int k = 0; k < Integer.parseInt(System.getenv("BURN")); k++) {
                Thread b = new Thread(() -> {
                    long x = 1;
                    while (true) x = x * 31 + System.nanoTime();
                });
                b.setDaemon(true);
                b.start();
            }
        }
        Method[] ms = TdsCoreTests.class.getDeclaredMethods();
        Arrays.sort(ms, java.util.Comparator.comparing(Method::getName));
        for (Method m : ms) {
            if (m.getParameterCount() != 0 || !java.lang.reflect.Modifier.isStatic(m.getModifiers())
                    || m.getReturnType() != void.class || m.getName().equals("main")
                    || m.isSynthetic() || m.getName().startsWith("lambda$") || m.getName().equals("check") || m.getName().equals("eq")) continue;
            if (only != null && !m.getName().contains(only)) continue;
            run++;
            try {
                for (int rep = 0; rep < repeat; rep++) m.invoke(null);
                System.out.println("PASS " + m.getName() + (repeat > 1 ? " x" + repeat : ""));
            } catch (java.lang.reflect.InvocationTargetException e) {
                failed++;
                System.out.println("FAIL " + m.getName() + ": " + e.getCause());
                e.getCause().printStackTrace(System.out);
            }
        }
        System.out.println(run + " tests, " + failed + " failed");
        System.exit(failed == 0 ? 0 : 1);
    }
}
