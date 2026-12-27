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
    }

    /** T3: a txn that never holds still is an error, not an approximation; pinned counts carry their txn */
    static void freeze_with_moving_txn_is_an_error_and_pinned_counts_carry_their_txn() {
        long[] n = {0};
        try {
            HistoryIndex.freezeHistory(() -> n[0]++, () -> HistoryIndex.Bounds.EMPTY_AT_ZERO, 3, () -> {});
            check(false, "must throw");
        } catch (HistoryIndex.HistoryNotStableException e) {
            check(e.getMessage().contains("fromPinnedBuckets"), e.getMessage());
        }
        HistoryIndex.Frozen f = HistoryIndex.fromPinnedBuckets(105, 200, new long[] {100, 120}, new long[] {3, 2}, 42);
        check(f.f() == 42 && Arrays.equals(f.history().cum(), new long[] {0, 3, 5}), "pinned");
        try {
            HistoryIndex.fromPinnedBuckets(0, 10, new long[0], new long[0], -1);
            check(false, "must throw");
        } catch (IllegalArgumentException expected) {
            // ok
        }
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
        LiveIndex.Config c0 = cfg(t, 0, 0, 0, false);
        c0.streamWatermark = false; // the clock watermark W = now (a table not stamped in commit order)
        LiveIndex idx = new LiveIndex(c0);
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

    // ---- core fixes (T1-T4) ---------------------------------------------------------------

    static TestBatch asUpsert(TestBatch b) {
        List<TestBatch.Row> o = new ArrayList<>();
        for (TestBatch.Row x : b.rowsForTest()) o.add(new TestBatch.Row(x.ts(), x.id(), x.val(), x.seq(), Op.UPSERT, x.book()));
        return TestBatch.of(o);
    }

    /** 60 rows (ts now-1, id now), one late insert so the tail is LATE, then every RANGE evicted */
    static LiveIndex coldIndex(FakeTable t, Long coldMerge) throws Exception {
        LiveIndex.Config cf = cfg(t, 0, 0, 0, false);
        if (coldMerge != null) cf.coldMergeTicks = coldMerge;
        LiveIndex idx = new LiveIndex(cf);
        for (long now = 1; now <= 60; now++) idx.push(t.commit(r(now - 1, now)), now);
        idx.push(t.commit(r(0, 500)), 100);
        idx.setHotBudget(0);
        return idx;
    }

    /** T2: a late UPSERT with an unknown key in an evicted RANGE must not shift a counted row on a re-read */
    static void late_upsert_with_unknown_key_does_not_shift_cold_rereads() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = coldIndex(t, null);
        List<Long> before = view(idx, t);
        // new key (ts 10, id 7001) applied by QuestDB, pushed as op 2; and a replacement of id 21 (ts 20)
        idx.push(asUpsert(t.commit(r(10, 7001))), 200);
        idx.push(asUpsert(t.commit(new long[] {20, 21, 5})), 201);
        check(idx.stats().unresolvedKeys() == 2 && idx.upsertUnknown() == 2, "both wait for the probe");
        for (int round = 0; round < 2; round++) {
            Page p = idx.read(0, (int) idx.size(), t::fetch);
            List<Long> v = TestBatch.ids(p);
            eq(v.subList(0, before.size()), before);
            check(p.extra() == 1 && p.unattributed() == 0 && p.missing() == 0,
                    "extra " + p.extra() + " unattributed " + p.unattributed());
        }
        // the probe says: 7001 is new, 21 replaced a counted row
        int done = LiveIndex.resolveUnknownKeys(new Object(), idx, (lo, hi, key, seq) -> {
            long ts = (Long) ((List<?>) key).get(0);
            check(lo <= ts && ts < hi, "range bounds");
            return ((List<?>) key).get(1).equals(7001L);
        });
        check(done == 2 && idx.stats().unresolvedKeys() == 0, "resolved");
        Page p = idx.read(0, (int) idx.size(), t::fetch);
        eq(TestBatch.ids(p).subList(0, before.size()), before);
        check(p.extra() == 0 && p.missing() == 0, "excluded like an insert: extra " + p.extra());
        eq(TestBatch.ids(p).subList(before.size(), before.size() + 2), List.of(7001L, 21L));
    }

    /** hot RANGE: the hot copy is what was counted, decided at once (no probe), exactly */
    static void late_upsert_in_a_hot_range_is_decided_from_the_hot_copy() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 0, false);
        for (long now = 1; now <= 60; now++) idx.push(t.commit(r(now - 1, now)), now);
        idx.push(t.commit(r(0, 500)), 100);
        List<Long> before = view(idx, t);
        idx.push(asUpsert(t.commit(r(10, 7001))), 200); // new
        idx.push(asUpsert(t.commit(new long[] {20, 21, 5})), 201); // replacement
        check(idx.stats().unresolvedKeys() == 0, "nothing waits");
        idx.setHotBudget(0);
        Page p = idx.read(0, (int) idx.size(), t::fetch);
        eq(TestBatch.ids(p).subList(0, before.size()), before);
        check(p.extra() == 0 && p.missing() == 0, "extra " + p.extra() + " missing " + p.missing());
    }

    /** extras nobody can explain are counted and only trimmed inside their own segment */
    static void unattributed_extra_is_counted() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = coldIndex(t, null);
        List<Long> before = view(idx, t);
        t.injectSilently(30, 7001);
        Page p = idx.read(0, (int) idx.size(), t::fetch);
        check(p.extra() == 1 && p.unattributed() == 1 && idx.unattributedExtra() == 1, "counted");
        check(p.rows() == before.size(), "size frozen");
    }

    /** T4: metadata is compact and bounded over a simulated hour at one segment per second */
    static void segment_metadata_is_compact_and_bounded_over_an_hour() throws Exception {
        for (long merge : new long[] {0, 60_000}) {
            FakeTable t = new FakeTable();
            LiveIndex.Config cf = cfg(t, 0, 0, 0, false);
            cf.alignTicks = 1;
            cf.segmentTicks = 1000; // ticks = ms, one segment per second
            cf.hotBudgetRows = 50;
            cf.coldMergeTicks = merge;
            LiveIndex idx = new LiveIndex(cf);
            long id = 1;
            for (long sec = 1; sec <= 3600; sec++) {
                long now = sec * 1000;
                idx.push(t.commit(r(now - 500, id++), r(now - 400, id++)), now);
            }
            LiveIndex.Stats st = idx.stats();
            long perSeg = st.metadataBytes() / Math.max(1, st.segments());
            check(perSeg <= 128, "bytes per segment " + perSeg);
            if (merge == 0) check(st.segments() >= 3500, "segments " + st.segments());
            else check(st.segments() <= 3600 / 60 + 40, "merged segments " + st.segments() + " bytes " + st.metadataBytes());
            check(st.metadataBytes() <= 400_000, "metadata " + st.metadataBytes());
            List<Long> hot = TestBatch.ids(idx.read(0, (int) idx.size(), t::fetch));
            eq(new HashSet<>(hot), tableIds(t));
            check(idx.extraRows() == 0 && idx.missingRows() == 0, "no extra/missing");
        }
    }

    /** T4: a page of an evicted RANGE fetches only the sub-range it needs, with the same rows */
    static void sub_range_fetch_equals_whole_segment_result() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex.Config cf = cfg(t, 0, 0, 0, false);
        cf.segmentTicks = 1_000_000;
        cf.anchorRows = 8;
        LiveIndex idx = new LiveIndex(cf);
        long id = 1;
        long[][] rows = new long[3000][];
        for (int i = 0; i < 3000; i++) rows[i] = r(i / 3, id++); // 3 rows per ts: runs of equal ts
        idx.push(t.commit(rows), 1000);
        idx.push(t.commit(r(5, 99_999)), 1001); // LATE tail, so the RANGE can be evicted
        List<Long> hot = view(idx, t);
        idx.setHotBudget(0);
        long[] fetched = {0};
        RangeFetcher counting = (lo, hi) -> {
            RowBatch b = t.fetch(lo, hi);
            fetched[0] += b.size();
            return b;
        };
        Random rnd = new Random(11);
        long maxFetch = 0;
        for (int k = 0; k < 200; k++) {
            int off = rnd.nextInt(hot.size() - 1), n = 1 + rnd.nextInt(40);
            fetched[0] = 0;
            Page p = idx.read(off, n, counting);
            eq(TestBatch.ids(p), hot.subList(off, Math.min(hot.size(), off + n)));
            check(p.extra() == 0 && p.missing() == 0, "no extra/missing");
            maxFetch = Math.max(maxFetch, fetched[0]);
        }
        check(maxFetch <= 3 * (40 + 2 * 8 + 6), "sub-range only: fetched " + maxFetch + " of 3000");
        eq(view(idx, t), hot); // the whole table in one page is the same
    }

    /** T1: LATE rows are RAM only: past maxLateRows the table fails with a clear error */
    static void max_late_rows_fails_the_table() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex.Config cf = cfg(t, 0, 0, 0, false);
        cf.maxLateRows = 5;
        LiveIndex idx = new LiveIndex(cf);
        for (long now = 1; now <= 20; now++) idx.push(t.commit(r(now - 1, now)), now);
        idx.push(t.commit(r(1, 901), r(2, 902), r(3, 903), r(4, 904), r(5, 905)), 30);
        check(idx.lateRows() == 5 && idx.failure() == null, "at the bound");
        try {
            idx.push(t.commit(r(6, 906)), 31);
            check(false, "must fail");
        } catch (LiveIndex.TableFailedException e) {
            check(e.getMessage().contains("late rows") && e.getMessage().contains("5"), e.getMessage());
        }
        check(idx.failure() != null && idx.lateRows() == 5, "failed, nothing added");
        try {
            idx.push(t.commit(r(40, 907)), 41);
            check(false, "stays failed");
        } catch (LiveIndex.TableFailedException expected) {
            // ok
        }
    }

    static void table_recreated_message_is_classified() {
        check(qdb.deephaven.common.StreamErrors.isTableRecreated("table dropped or recreated: resubscribe"), "hub message");
        check(qdb.deephaven.common.StreamErrors.isTableRecreated("QuestDB: table dropped or recreated: resubscribe"), "prefixed");
        check(!qdb.deephaven.common.StreamErrors.isTableRecreated("subscriber too slow ... resnapshot and resubscribe"), "other");
        check(!qdb.deephaven.common.StreamErrors.isTableRecreated(null), "null");
    }

    static void subscriber_too_slow_is_recognised_by_status_and_message() {
        String real = "subscriber too slow: more than 2000000 rows pending; resnapshot and resubscribe";
        check(qdb.deephaven.common.StreamErrors.isSubscriberTooSlow((byte) 11, real), "the server's message");
        check(qdb.deephaven.common.StreamErrors.isSubscriberTooSlow((byte) 11, "QuestDB: " + real), "prefixed");
        check(!qdb.deephaven.common.StreamErrors.isSubscriberTooSlow((byte) 6, real), "other status");
        check(!qdb.deephaven.common.StreamErrors.isSubscriberTooSlow((byte) 11, "hub fell behind the WAL purge"), "other limit error");
        check(!qdb.deephaven.common.StreamErrors.isSubscriberTooSlow((byte) 11, null), "null");
    }

    static void resume_overflow_decisions() {
        var INITIAL = qdb.deephaven.common.ResumeOverflow.Round.INITIAL;
        var RESUME = qdb.deephaven.common.ResumeOverflow.Round.RESUME;
        var RESTARTED = qdb.deephaven.common.ResumeOverflow.Round.RESTART;
        var RETRY = qdb.deephaven.common.ResumeOverflow.Outcome.RETRY;
        var RESTART = qdb.deephaven.common.ResumeOverflow.Outcome.RESTART;
        var FAIL = qdb.deephaven.common.ResumeOverflow.Outcome.FAIL;
        check(qdb.deephaven.common.ResumeOverflow.decide(RESUME, 0) == RESTART, "a resume over the limit before its first batch");
        check(qdb.deephaven.common.ResumeOverflow.decide(RESUME, 3) == RETRY, "cut off during a resume's stream");
        check(qdb.deephaven.common.ResumeOverflow.decide(INITIAL, 7) == RETRY, "cut off during normal streaming");
        check(qdb.deephaven.common.ResumeOverflow.decide(INITIAL, 0) == RETRY, "the initial query is retried as before");
        check(qdb.deephaven.common.ResumeOverflow.decide(RESTARTED, 0) == FAIL, "a restart over the limit must not loop");
        check(qdb.deephaven.common.ResumeOverflow.decide(RESTARTED, 2) == RETRY, "a restart that streamed resumes");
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

    // ---- key store, horizon, pinned history, symbol filter, safety net, progress ----------------

    static long hashOf(long i) {
        long h = i * 0x9E3779B97F4A7C15L;
        return h ^ (h >>> 31);
    }

    static void key_store_add_contains_expire_seal() {
        KeyStore k = new KeyStore(100, 10, 0);
        for (long ts = 0; ts < 50; ts++) k.add(ts, hashOf(ts));
        k.add(-5, 1); // below coveredFrom: ignored
        check(k.size() == 50 && k.bucketCount() == 5, "size " + k.size() + " buckets " + k.bucketCount());
        for (long ts = 0; ts < 50; ts++) check(k.contains(ts, hashOf(ts)), "contains " + ts);
        check(!k.contains(13, hashOf(4)) && !k.contains(3, hashOf(1000)), "other bucket / other key");
        check(!k.contains(-5, 1) && !k.covers(-5) && k.covers(0), "coverage");
        k.add(7, 0); // hash 0 is a valid key
        check(k.contains(7, 0) && !k.contains(17, 0), "zero hash");
        k.expire(125); // cut 25: buckets [0,10) and [10,20) end at or before it
        check(k.bucketCount() == 3 && !k.covers(19) && k.covers(20) && !k.contains(5, hashOf(5)), "expired");
        check(k.contains(20, hashOf(20)) && k.contains(49, hashOf(49)), "kept");
    }

    /** the sizing case: 300 rows/s for 6 h = 6.48 M keys in 1 h buckets, 8-16 bytes per row */
    static void key_store_300_rows_per_second_for_6_hours() {
        long sec = 1_000_000_000L, hour = 3600 * sec;
        KeyStore k = new KeyStore(6 * hour, hour, 0);
        long n = 300L * 6 * 3600, step = sec / 300;
        long t0 = System.nanoTime();
        for (long i = 0; i < n; i++) k.add(i * step, hashOf(i));
        long addMs = (System.nanoTime() - t0) / 1_000_000;
        check(k.size() == n && k.bucketCount() == 6, "size " + k.size());
        double perRow = (double) k.bytes() / n;
        check(perRow >= 8 && perRow <= 16, "bytes per row " + perRow);
        Random rnd = new Random(1);
        for (int q = 0; q < 200_000; q++) {
            long i = (rnd.nextLong() & Long.MAX_VALUE) % n;
            check(k.contains(i * step, hashOf(i)), "member " + i);
        }
        int fp = 0;
        for (int q = 0; q < 200_000; q++) {
            long i = n + q; // never added
            if (k.contains((q % n) * step, hashOf(i))) fp++;
        }
        check(fp == 0, "false positives " + fp);
        k.expire(6 * hour + hour + 1); // one hour later: the first bucket goes
        check(k.bucketCount() == 5 && !k.covers(hour - 1) && k.covers(hour), "horizon");
        System.out.printf("  key store: %d keys, %.1f MB, %.2f bytes/row, add %d ms%n", n, k.bytes() / 1e6, perRow, addMs);
    }

    /** a late upsert into an evicted RANGE is decided at once by the key store: nothing waits, re-reads exact */
    static void late_upsert_answered_by_the_key_store() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex.Config cf = cfg(t, 0, 0, 0, false);
        cf.keys = new KeyStore(1_000_000, 10, 0);
        LiveIndex idx = new LiveIndex(cf);
        for (long now = 1; now <= 60; now++) idx.push(t.commit(r(now - 1, now)), now);
        idx.push(t.commit(r(0, 500)), 100);
        idx.setHotBudget(0);
        List<Long> before = view(idx, t);
        idx.push(asUpsert(t.commit(r(10, 7001))), 200); // new key
        idx.push(asUpsert(t.commit(new long[] {20, 21, 5})), 201); // replaces the counted (20, 21)
        LiveIndex.Stats st = idx.stats();
        check(st.unresolvedKeys() == 0 && st.keysAnsweredLocally() == 2 && st.keyStoreKeys() == 62,
                "answered locally: " + st);
        Page p = idx.read(0, (int) idx.size(), t::fetch);
        eq(TestBatch.ids(p).subList(0, before.size()), before);
        check(p.extra() == 0 && p.missing() == 0 && p.unattributed() == 0, "exact: extra " + p.extra());
        eq(TestBatch.ids(p).subList(before.size(), before.size() + 2), List.of(7001L, 21L));
    }

    /** an upsert older than the key horizon cannot be decided: the table fails with a resync message */
    static void upsert_older_than_the_key_horizon_fails_the_table() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex.Config cf = cfg(t, 0, 0, 0, false);
        cf.keys = new KeyStore(30, 10, 0); // keep 30 ticks of keys
        LiveIndex idx = new LiveIndex(cf);
        for (long now = 1; now <= 60; now++) idx.push(t.commit(r(now - 1, now)), now);
        idx.setHotBudget(0);
        check(!cf.keys.covers(5) && cf.keys.covers(40), "horizon moved: covered from " + cf.keys.coveredFrom());
        long size = idx.size();
        try {
            idx.push(asUpsert(t.commit(r(5, 9001))), 61);
            check(false, "must fail");
        } catch (LiveIndex.TableFailedException e) {
            check(e.getMessage().contains("Resync") && e.getMessage().contains("key_horizon_seconds"), e.getMessage());
        }
        check(idx.size() == size && idx.lateRows() == 0, "nothing added");
        try {
            idx.push(t.commit(r(61, 9002)), 62);
            check(false, "stays failed");
        } catch (LiveIndex.TableFailedException expected) {
            // ok
        }
        // inside the horizon the same thing is answered
        FakeTable t2 = new FakeTable();
        LiveIndex.Config c2 = cfg(t2, 0, 0, 0, false);
        c2.keys = new KeyStore(30, 10, 0);
        LiveIndex i2 = new LiveIndex(c2);
        for (long now = 1; now <= 60; now++) i2.push(t2.commit(r(now - 1, now)), now);
        i2.setHotBudget(0);
        i2.push(asUpsert(t2.commit(r(35, 9001))), 61);
        check(i2.stats().keysAnsweredLocally() == 1 && i2.failure() == null, "covered");
    }

    /**
     * History counted at the HISTOGRAM's seqTxn (f0) while the stream was already running (SUBSCRIBE first):
     * buffered rows committed before the count are dropped, rows after it are late rows, each row once.
     */
    static void pinned_history_with_subscribe_before_histogram() throws Exception {
        FakeTable t = new FakeTable();
        for (long i = 0; i < 40; i++) t.commit(r(i, 1000 + i));
        TestBatch snap = t.snapshot(40); // SUBSCRIBE SINCE 40 started: its snapshot (empty) and then the tail
        TestBatch beforeCount = t.commit(r(12, 77), r(41, 78)); // committed after SUBSCRIBE, before HISTOGRAM
        long f0 = t.txn;
        HistoryIndex.Bounds b = t.history(40);
        long[] starts = Arrays.copyOf(b.bounds(), b.bounds().length - 1), counts = new long[starts.length];
        for (int k = 0; k < counts.length; k++) counts[k] = b.cum()[k + 1] - b.cum()[k];
        HistoryIndex.Frozen fr = HistoryIndex.fromPinnedBuckets(0, 40, starts, counts, f0);
        TestBatch afterCount = t.commit(r(13, 88)); // after HISTOGRAM: late
        LiveIndex.Config c = new LiveIndex.Config(ORDER, 40, fr.f(), fr.history());
        c.alignTicks = 1;
        c.segmentTicks = 20;
        LiveIndex idx = new LiveIndex(c);
        idx.push(snap, 41);
        idx.push(beforeCount, 42);
        idx.push(afterCount, 43);
        idx.fold(60);
        List<Long> v = view(idx, t);
        check(Collections_count(v, 77) == 1 && Collections_count(v, 88) == 1 && Collections_count(v, 78) == 1, "once");
        eq(new HashSet<>(v), tableIds(t));
        check(unique(v) && idx.lateRows() == 1, "late " + idx.lateRows());
    }

    /**
     * Symbol filter: QuestDB filters the stream, the history counts and the page queries alike, so the index and
     * its key store only ever see the subscribed symbol. Rows of other symbols (val 2 here) land in QuestDB
     * without a push and must not show up as extra rows; DEDUP keys include the symbol, so an upsert of the
     * subscribed symbol is judged against its own keys only.
     */
    static void symbol_filter_keys_history_and_pages() throws Exception {
        FakeTable t = new FakeTable();
        java.util.function.Predicate<TestBatch.Row> mine = x -> x.val() == 1;
        long id = 1;
        for (long ts = 0; ts < 30; ts++) {
            t.commit(new long[] {ts, id++, 1});
            t.commit(new long[] {ts, id++, 2});
        }
        RangeFetcher filtered = (lo, hi) -> {
            List<TestBatch.Row> o = new ArrayList<>();
            for (TestBatch.Row x : t.fetch(lo, hi).rowsForTest()) if (mine.test(x)) o.add(x);
            return TestBatch.of(o);
        };
        HistoryIndex.Bounds b = HistoryIndex.fromBuckets(0, 30, new long[] {0, 10, 20}, new long[] {
                t.all().stream().filter(mine).filter(x -> x.ts() < 10).count(),
                t.all().stream().filter(mine).filter(x -> x.ts() >= 10 && x.ts() < 20).count(),
                t.all().stream().filter(mine).filter(x -> x.ts() >= 20 && x.ts() < 30).count()});
        KeyStore keys = new KeyStore(1_000_000, 10, 0);
        RowBatch hist = filtered.fetch(0, 30); // the history key load, filtered like everything else
        for (int i = 0; i < hist.size(); i++) keys.add(hist.ts(i), hist.keyHash(i));
        LiveIndex.Config c = new LiveIndex.Config(ORDER, 30, t.txn, b);
        c.alignTicks = 1;
        c.segmentTicks = 20;
        c.keys = keys;
        LiveIndex idx = new LiveIndex(c);
        check(idx.size() == 30, "only the subscribed symbol is counted: " + idx.size());
        TestBatch.Row counted = t.all().stream().filter(mine).filter(x -> x.ts() == 5).findFirst().orElseThrow();
        TestBatch.Row other = t.all().stream().filter(mine.negate()).filter(x -> x.ts() == 6).findFirst().orElseThrow();
        List<Long> before = TestBatch.ids(idx.read(0, (int) idx.size(), filtered));
        // replacement of a counted key (same ts, id, symbol): not new
        // (the plugin sends an UPSERT for any key older than its dedup window, even when QuestDB kept the row as is)
        idx.push(TestBatch.of(List.of(new TestBatch.Row(5, counted.id(), 1, t.txn + 1, Op.UPSERT))), 40);
        // the other symbol's row moves into our symbol? no: different symbol = different DEDUP key; a new key of
        // ours at ts 6 is new even though the other symbol has a row there
        idx.push(asUpsert(t.commit(new long[] {6, 9001, 1})), 41);
        t.commit(new long[] {7, other.id() + 100_000, 2}); // other symbol: in QuestDB, never pushed, filtered out
        check(idx.stats().keysAnsweredLocally() == 2 && idx.stats().unresolvedKeys() == 0, "answered " + idx.stats());
        Page p = idx.read(0, (int) idx.size(), filtered);
        eq(TestBatch.ids(p).subList(0, before.size()), before);
        check(p.extra() == 0 && p.missing() == 0, "exact under the filter: extra " + p.extra() + " missing " + p.missing());
        eq(TestBatch.ids(p).subList(before.size(), before.size() + 2), List.of(counted.id(), 9001L));
    }

    /** settle 0 on a table whose rows turn out late: the safety net raises the settle (capped) and says so */
    static void safety_net_raises_settle_on_late_rows() throws Exception {
        FakeTable t = new FakeTable(false);
        LiveIndex.Config c = cfg(t, 0, 0, 0, false);
        c.streamWatermark = false; // rows 3 ticks behind the clock: late only against W = now
        c.safetyNet = true;
        c.safetyWindowTicks = 100;
        c.safetyLateRows = 5;
        c.safetyMaxSettle = 12;
        List<long[]> told = new ArrayList<>();
        c.onSettleRaised = (o, nw, late, lag) -> told.add(new long[] {o, nw, late, lag});
        LiveIndex idx = new LiveIndex(c);
        long id = 1;
        for (long now = 1; now <= 10; now++) idx.push(t.commit(r(now - 3, id++)), now); // 3 ticks behind
        check(idx.settle() >= 3 && idx.settleRaises() == 1 && told.size() == 1, "raised to " + idx.settle());
        check(told.get(0)[0] == 0 && told.get(0)[1] == idx.settle() && told.get(0)[2] == 6, Arrays.toString(told.get(0)));
        long lateAfterRaise = idx.lateRows();
        for (long now = 11; now <= 40; now++) idx.push(t.commit(r(now - 3, id++)), now);
        check(idx.lateRows() == lateAfterRaise, "no more late rows once settle covers the lag: " + idx.lateRows());
        for (long now = 41; now <= 80; now++) idx.push(t.commit(r(now - 30, id++)), now); // much later rows
        check(idx.settle() == 12, "capped at 12: " + idx.settle());
        idx.fold(200);
        List<Long> v = view(idx, t);
        check(unique(v) && v.size() == t.all().size(), "every row once");
        // an UPSERT / UPDATE flood never raises it (they are below W by nature)
        LiveIndex.Config c2 = cfg(new FakeTable(), 0, 0, 0, false);
        c2.safetyNet = true;
        c2.safetyLateRows = 1;
        LiveIndex i2 = new LiveIndex(c2);
        for (long now = 1; now <= 20; now++) i2.push(TestBatch.of(List.of(new TestBatch.Row(-1, now, 0, now, Op.UPSERT))), now + 10);
        check(i2.settle() == 0 && i2.settleRaises() == 0, "upserts do not count");
    }

    /**
     * One writer stamping in commit order (one row per tick, a flush every 5 ticks, each commit delivered 3 ticks
     * after its flush): with W = now every row stamped between a flush and the delivery of that flush's commit
     * arrives LATE in the next commit (the late_rows of live load); the stream watermark
     * (W <= newest pushed ts + 1) publishes every row at once and none is late.
     */
    static void stream_watermark_keeps_in_flight_rows_on_time() throws Exception {
        for (boolean stream : new boolean[] {false, true}) {
            FakeTable t = new FakeTable();
            LiveIndex.Config c = cfg(t, 0, 0, 0, false);
            c.streamWatermark = stream;
            LiveIndex idx = new LiveIndex(c);
            long id = 1;
            for (long flush = 5; flush <= 500; flush += 5) {
                long[][] rows = new long[5][];
                for (int k = 0; k < 5; k++) rows[k] = r(flush - 4 + k, id++); // stamped flush-4 .. flush
                idx.push(t.commit(rows), flush + 3);
                if (stream) check(idx.pendingRows() == 0, "every received row published at once");
            }
            idx.fold(10_000);
            List<Long> v = view(idx, t);
            check(unique(v) && new HashSet<>(v).equals(tableIds(t)), "exact");
            if (stream) {
                check(idx.lateRows() == 0, "stream watermark: no late rows, got " + idx.lateRows());
                eq(v, new ArrayList<>(new java.util.TreeSet<>(v))); // positions in stamp order
            } else {
                check(idx.lateRows() > 100, "clock watermark: in-flight rows late, got " + idx.lateRows());
            }
        }
    }

    /** a row that really is out of commit order is still late under the stream watermark, and exact */
    static void stream_watermark_out_of_order_rows_are_late() throws Exception {
        FakeTable t = new FakeTable();
        LiveIndex idx = index(t, 0, 0, 0, false);
        idx.push(t.commit(r(10, 1), r(11, 2)), 12);
        check(idx.watermark() == 12, "W = newest + 1: " + idx.watermark());
        idx.push(t.commit(r(13, 3)), 100); // W = 14, not 100
        check(idx.watermark() == 14 && idx.lateRows() == 0, "W " + idx.watermark());
        idx.push(t.commit(r(12, 4), r(20, 5)), 101); // 12 < W: a second clock behind, late
        check(idx.lateRows() == 1 && idx.watermark() == 21, "late " + idx.lateRows());
        // a writer clock ahead of ours: the clock term still bounds W, the row waits for the clock
        idx.push(t.commit(r(500, 6)), 102);
        check(idx.pendingRows() == 1 && idx.watermark() == 102, "ahead of now waits: W " + idx.watermark());
        idx.fold(501);
        check(idx.pendingRows() == 0 && idx.watermark() == 501, "folded once now passed it");
        List<Long> v = view(idx, t);
        check(unique(v) && new HashSet<>(v).equals(tableIds(t)), "exact");
    }

    /** a raised settle goes back to the configured one once no row was late for safetyDecayTicks */
    static void safety_net_lowers_settle_after_a_quiet_period() throws Exception {
        FakeTable t = new FakeTable(false);
        LiveIndex.Config c = cfg(t, 0, 0, 0, false);
        c.safetyNet = true;
        c.safetyWindowTicks = 100;
        c.safetyLateRows = 5;
        c.safetyMaxSettle = 64;
        c.safetyDecayTicks = 1000;
        List<long[]> lowered = new ArrayList<>();
        c.onSettleRaised = new LiveIndex.SettleListener() {
            @Override
            public void raised(long o, long nw, long late, long lag) {
            }

            @Override
            public void lowered(long o, long nw) {
                lowered.add(new long[] {o, nw});
            }
        };
        LiveIndex idx = new LiveIndex(c);
        long id = 1;
        idx.push(t.commit(r(100, id++)), 100);
        for (long now = 101; now <= 110; now++) idx.push(t.commit(r(now - 40, id++)), now); // out of order, late
        long raised = idx.settle();
        check(raised >= 40 && idx.settleRaises() == 1, "raised " + raised);
        long ts = 200;
        for (long now = 200; now <= 5000; now += 10) idx.push(t.commit(r(ts += 10, id++)), now); // in order
        check(idx.settle() == 0 && idx.settleLowers() == 1 && lowered.size() == 1, "lowered to 0: " + idx.settle());
        check(lowered.get(0)[0] == raised && lowered.get(0)[1] == 0, Arrays.toString(lowered.get(0)));
        check(idx.lateRows() == 10, "no late rows after the raise: " + idx.lateRows());
        // lateness comes back: raised again, and the next lowering waits twice as long (2000 ticks)
        long now = 5100;
        idx.push(t.commit(r(ts += 10, id++)), now);
        for (int k = 0; k < 10; k++) idx.push(t.commit(r(ts - 50 - k, id++)), ++now);
        check(idx.settleRaises() == 2 && idx.settle() > 0, "raised again " + idx.settle());
        long lastLate = now;
        while (now < lastLate + 1500) idx.push(t.commit(r(ts += 10, id++)), now += 10);
        check(idx.settle() > 0, "not lowered after 1500 ticks (window doubled)");
        while (now < lastLate + 2100) idx.push(t.commit(r(ts += 10, id++)), now += 10);
        check(idx.settle() == 0 && idx.settleLowers() == 2, "lowered after 2000 ticks: " + idx.settle());
        idx.fold(100_000);
        List<Long> v = view(idx, t);
        check(unique(v) && v.size() == t.all().size(), "every row once");
    }

    /** PROGRESS markers: split off before decoding (every column of a marker row is NULL), T taken as caught up */
    static void progress_markers_are_split_before_decoding() {
        // a synthetic pushed batch: op, seq and one nullable data column; rows 2 and 5 are markers
        int[] op = {0, 0, 4, 0, 3, 4, 0};
        long[] seq = {7, 7, 9, 10, 10, 12, 13};
        Long[] price = {1L, 2L, null, 4L, 5L, null, 7L};
        long[] maxT = {-1};
        int[] data = qdb.deephaven.common.ProgressMarkers.dataRows(op.length, r -> op[r], r -> seq[r], maxT);
        eq(Arrays.toString(data), "[0, 1, 3, 4, 6]");
        check(maxT[0] == 12, "marker txn " + maxT[0]);
        int[] runs = qdb.deephaven.common.ProgressMarkers.runs(data, op.length);
        eq(Arrays.toString(runs), "[0, 2, 3, 5, 6, 7]");
        long sum = 0;
        for (int k = 0; k < runs.length; k += 2) {
            for (int r = runs[k]; r < runs[k + 1]; r++) sum += price[r]; // NPE if a marker row were decoded
        }
        check(sum == 19, "decoded data rows only");
        long[] none = {-1};
        check(qdb.deephaven.common.ProgressMarkers.dataRows(3, r -> 0, r -> 1, none) == null && none[0] == -1,
                "no marker: no allocation, no txn");
        long[] all = {-1};
        eq(Arrays.toString(qdb.deephaven.common.ProgressMarkers.dataRows(2, r -> 4, r -> 5 + r, all)), "[]");
        check(all[0] == 6, "marker-only batch");
        eq(Arrays.toString(qdb.deephaven.common.ProgressMarkers.runs(null, 4)), "[0, 4]");
        eq(qdb.deephaven.common.ProgressMarkers.clause(0), " PROGRESS");
        eq(qdb.deephaven.common.ProgressMarkers.clause(5), " PROGRESS 10");
        eq(qdb.deephaven.common.ProgressMarkers.clause(100), " PROGRESS 100");
    }

    /** a cold read waits for the applied txn; a PROGRESS marker (no rows) ends the wait long before the timeout */
    static void progress_marker_ends_the_page_read_wait() throws Exception {
        FakeTable t = new FakeTable();
        Object lock = new Object();
        LiveIndex idx = coldIndex(t, null);
        long applied = t.txn + 50; // QuestDB applied 50 more txns of other symbols: no rows for us
        Thread marker = new Thread(() -> {
            try {
                Thread.sleep(30);
            } catch (InterruptedException e) {
                return;
            }
            synchronized (lock) {
                idx.noteProgress(applied);
            }
        });
        long t0 = System.nanoTime();
        marker.start();
        Page p = PageReader.read(lock, idx, 0, 10, t::fetch, ORDER, () -> applied, 10_000_000_000L);
        long ms = (System.nanoTime() - t0) / 1_000_000;
        marker.join();
        check(ms < 5_000 && idx.maxSeq() >= applied, "waited " + ms + " ms for the marker");
        check(p.rows() == 10 && p.extra() == 0, "page");
        check(idx.stats().progressTxn() == applied, "progress stat");
    }

    // ---- review fixes: start failure, retry-forever loop ---------------------------------

    static void prebuffer_cap_fails_and_releases() {
        PreBuffer p = new PreBuffer(100);
        p.add("a", 1L, 60);
        eq(p.rows(), 60L);
        boolean threw = false;
        try {
            p.add("b", 2L, 60);
        } catch (IllegalStateException e) {
            threw = e.getMessage().contains("pre_max_rows");
        }
        check(threw, "cap exceeded must fail with a message naming the option");
        eq(p.batches().size(), 0);
        eq(p.rows(), 0L);
        p.add("c", 3L, 10); // usable again after release
        eq(p.batches().size(), 1);
    }

    static void failure_tracker_resets_only_after_handled_batch() {
        qdb.deephaven.common.FailureTracker f = new qdb.deephaven.common.FailureTracker();
        // a handler that throws on every batch: batchHandled is never reached, failures keep growing
        for (int i = 1; i <= 16; i++) eq(f.failed(), i);
        check(qdb.deephaven.common.FailureTracker.loud(16), "ERROR at 16");
        check(!qdb.deephaven.common.FailureTracker.loud(15) && !qdb.deephaven.common.FailureTracker.loud(8), "not before 16");
        eq(qdb.deephaven.common.FailureTracker.backoffMillis(16), 8000L);
        eq(qdb.deephaven.common.FailureTracker.backoffMillis(1), 1000L);
        f.batchHandled();
        eq(f.count(), 0);
    }

    static void fatal_classifier_and_one_error_loop() {
        var fatal = new qdb.deephaven.common.FatalStreamException("schema changed");
        check(qdb.deephaven.common.StreamErrors.fatalOf(fatal) == fatal, "direct");
        check(qdb.deephaven.common.StreamErrors.fatalOf(new RuntimeException("wrapped", new RuntimeException(fatal))) == fatal, "in cause chain");
        check(qdb.deephaven.common.StreamErrors.fatalOf(new IllegalStateException("plain")) == null, "plain is retried");
        check(qdb.deephaven.common.StreamErrors.fatalOf(null) == null, "null");
        // the run-loop contract with a fake handler: fatal -> exactly one error + onFatal, loop exits;
        // anything else -> retried
        int[] errors = {0}, fatals = {0}, attempts = {0};
        java.util.function.Supplier<RuntimeException> handler = () -> {
            attempts[0]++;
            return attempts[0] < 3 ? new IllegalStateException("boom") : fatal;
        };
        qdb.deephaven.common.FailureTracker f = new qdb.deephaven.common.FailureTracker();
        while (true) {
            Throwable t = handler.get();
            var ft = qdb.deephaven.common.StreamErrors.fatalOf(t);
            if (ft != null) {
                errors[0]++;
                fatals[0]++;
                break;
            }
            f.failed();
        }
        eq(errors[0], 1);
        eq(fatals[0], 1);
        eq(attempts[0], 3);
        eq(f.count(), 2);
    }

    static void options_key_separates_tables() {
        java.util.Map<String, Object> a = new java.util.HashMap<>(), b = new java.util.HashMap<>();
        eq(OptionsKey.of(a), OptionsKey.of(null));
        b.put("settle_ms", 300L);
        check(!OptionsKey.of(a).equals(OptionsKey.of(b)), "settle_ms in key");
        b.clear();
        b.put("history_seconds", 5L);
        check(!OptionsKey.of(a).equals(OptionsKey.of(b)), "history_seconds in key");
    }

    /** A22: every option that changes behaviour separates instances (stream_watermark=False used to return the existing table) */
    static void options_key_has_every_option() {
        java.util.Map<String, Object> a = new java.util.HashMap<>();
        for (String k : new String[] {"hot_rows", "page_size", "pool", "read_wait_ms", "progress_ms", "settle_cap_ms",
                "safety_late_rows", "pre_max_rows"}) {
            java.util.Map<String, Object> b = new java.util.HashMap<>();
            b.put(k, 7L);
            check(!OptionsKey.of(a).equals(OptionsKey.of(b)), k + " in key");
        }
        for (String k : new String[] {"safety_net", "stream_watermark"}) {
            java.util.Map<String, Object> b = new java.util.HashMap<>();
            b.put(k, "false");
            check(!OptionsKey.of(a).equals(OptionsKey.of(b)), k + " in key");
        }
        java.util.Map<String, Object> cf = new java.util.HashMap<>();
        cf.put("column_fetch", "true");
        check(!OptionsKey.of(a).equals(OptionsKey.of(cf)), "column_fetch in key");
        java.util.Map<String, Object> same = new java.util.HashMap<>();
        same.put("hot_rows", "200000"); // a string or a Long of the default is the same instance
        same.put("stream_watermark", true);
        eq(OptionsKey.of(a), OptionsKey.of(same));
    }

    /** A7: a failed index (late-row cap, key horizon) is a fatal stream error: PushStream stops instead of resubscribing forever */
    static void table_failure_is_fatal_for_the_stream() {
        var f = new LiveIndex.TableFailedException("more than 1 late rows");
        check(qdb.deephaven.common.StreamErrors.fatalOf(f) == f, "TableFailedException is fatal");
        check(qdb.deephaven.common.StreamErrors.fatalOf(new RuntimeException("wrapped", f)) == f, "also in a cause chain");
        check(qdb.deephaven.common.StreamErrors.fatalOf(new IllegalStateException("outage")) == null, "an outage is retried");
    }

    /** A21: a waiter does not strand when the client holding the last slot failed (the old take() waited forever) */
    static void client_pool_waiter_gets_a_slot_when_a_client_fails() throws Exception {
        java.util.concurrent.atomic.AtomicInteger made = new java.util.concurrent.atomic.AtomicInteger();
        ClientPool<AutoCloseable> pool = new ClientPool<>(1, () -> {
            return new AutoCloseable() { // a new object per client (a non-capturing lambda would be one singleton)
                final int id = made.incrementAndGet();

                @Override
                public void close() {
                }
            };
        });
        AutoCloseable first = pool.borrow();
        java.util.concurrent.CompletableFuture<AutoCloseable> waiter =
                java.util.concurrent.CompletableFuture.supplyAsync(() -> {
                    try {
                        return pool.borrow();
                    } catch (InterruptedException e) {
                        throw new IllegalStateException(e);
                    }
                });
        Thread.sleep(150);
        check(!waiter.isDone(), "the waiter waits while the slot is taken");
        pool.discard(first); // the query failed: its client is dropped, nothing is offered to the idle queue
        AutoCloseable second = waiter.get(5, java.util.concurrent.TimeUnit.SECONDS);
        check(second != first && made.get() == 2, "a new client for the freed slot");
        pool.release(second);
        check(pool.borrow() == second, "a healthy client is reused");
        eq(pool.open(), 1);
    }

    static void client_pool_closes_a_client_returned_after_close() throws Exception {
        java.util.concurrent.atomic.AtomicInteger closed = new java.util.concurrent.atomic.AtomicInteger();
        ClientPool<AutoCloseable> pool = new ClientPool<>(2, () -> closed::incrementAndGet);
        AutoCloseable borrowed = pool.borrow();
        pool.close();
        eq(closed.get(), 0);
        pool.release(borrowed);
        eq(closed.get(), 1);
        eq(pool.open(), 0);
    }

    /** A9: the schema read sends the bearer token and gives up on a server that never answers */
    static void schema_read_sends_token_and_times_out() throws Exception {
        String[] auth = {null};
        var srv = com.sun.net.httpserver.HttpServer.create(new java.net.InetSocketAddress("127.0.0.1", 0), 0);
        srv.createContext("/exec", ex -> {
            auth[0] = ex.getRequestHeaders().getFirst("Authorization");
            byte[] body = ("{\"dataset\":[[\"ts\",\"TIMESTAMP_NS\",false,true],[\"k\",\"SYMBOL\",true,false],"
                    + "[\"b\",\"DOUBLE[][]\",false,false]]}").getBytes();
            ex.sendResponseHeaders(200, body.length);
            ex.getResponseBody().write(body);
            ex.close();
        });
        srv.start();
        try {
            int port = srv.getAddress().getPort();
            TdsSchema s = TdsSchema.read("127.0.0.1", port, "t", "tok123");
            eq(auth[0], "Bearer tok123");
            eq(s.tsColumn, "ts");
            eq(s.upsertKeys.size(), 1);
            eq(s.arrayDims.get("b"), 2);
            auth[0] = "none";
            TdsSchema.read("127.0.0.1", port, "t", null);
            check(auth[0] == null, "no token, no header");
        } finally {
            srv.stop(0);
        }
        // a server that accepts and never answers: the read ends at REQUEST_TIMEOUT, it does not block forever
        try (var dead = new java.net.ServerSocket(0, 5, java.net.InetAddress.getByName("127.0.0.1"))) {
            long t0 = System.nanoTime();
            try {
                TdsSchema.read("127.0.0.1", dead.getLocalPort(), "t", null);
                check(false, "should time out");
            } catch (java.io.IOException expected) {
                long ms = (System.nanoTime() - t0) / 1_000_000;
                check(ms < TdsSchema.REQUEST_TIMEOUT.toMillis() + 5000, "timed out after " + ms + " ms");
            }
        }
    }

    // ---- ColumnPages (column_fetch) --------------------------------------------------------

    /** a one-row page; {@code cols} is what the loader was asked for */
    private static Page columnPage(boolean history) {
        return new Page(List.of(new Piece(TestBatch.of(List.of(new TestBatch.Row(1, 1, 0, 0, Op.HISTORY))), null, 0, 1,
                history)), 1, 0, 0);
    }

    private static java.util.BitSet bits(int... cols) {
        java.util.BitSet b = new java.util.BitSet();
        for (int c : cols) b.set(c);
        return b;
    }

    /** the columns read on one page are fetched together on the next; a later scan of one column fetches only that */
    static void column_pages_fetch_what_the_previous_page_used() throws Exception {
        List<Object> loads = new ArrayList<>();
        ColumnPages p = new ColumnPages(5, 100, (page, c) -> page);
        ColumnPages.Loader l = want -> {
            loads.add(want.clone());
            return columnPage(true);
        };
        for (long first = 0; first < 3; first++) {
            for (int c : new int[] {1, 3}) p.get(first, 1, c, l);
        }
        eq(loads, List.of(bits(1), bits(3), bits(1, 3), bits(1, 3)));
        loads.clear();
        for (long first = 0; first < 3; first++) p.get(first, 1, 4, l);
        eq(loads, List.of(bits(4), bits(4), bits(4)));
        loads.clear();
        for (long first = 0; first < 3; first++) p.get(first, 1, 3, l);
        eq(loads, List.of()); // still cached
    }

    /** late rows need the key columns: that page is read whole and serves every column, the next one is narrow again */
    static void column_pages_read_everything_for_late_rows() throws Exception {
        List<Object> loads = new ArrayList<>();
        ColumnPages p = new ColumnPages(3, 100, (page, c) -> page);
        ColumnPages.Loader late = want -> {
            loads.add(want.clone());
            if (want.cardinality() < 3) throw new MissingColumnsException(false);
            return columnPage(true);
        };
        for (int c = 0; c < 3; c++) p.get(0, 1, c, late);
        eq(loads, List.of(bits(0), bits(0, 1, 2)));
        check(!p.ties(), "late rows are not ties");
        loads.clear();
        for (long first = 7; first < 9; first++) { // page 7 follows a page read in all columns, page 8 one read in one
            p.get(first, 1, 0, want -> {
                loads.add(want.clone());
                return columnPage(true);
            });
        }
        eq(loads, List.of(bits(0, 1, 2), bits(0)));
    }

    /** after a tie the table always reads whole rows: the order of equal timestamps depends on every column */
    static void column_pages_stay_wide_after_a_tie() throws Exception {
        List<Object> loads = new ArrayList<>();
        ColumnPages p = new ColumnPages(3, 100, (page, c) -> page);
        ColumnPages.Loader l = want -> {
            loads.add(want.clone());
            if (want.cardinality() < 3) throw new MissingColumnsException(true);
            return columnPage(true);
        };
        p.get(0, 1, 2, l);
        p.get(1, 1, 2, l);
        eq(loads, List.of(bits(2), bits(0, 1, 2), bits(0, 1, 2)));
        check(p.ties(), "ties");
    }

    /** a failed load is not kept, pages served from RAM are not cached, the cache is bounded */
    static void column_pages_failures_hot_pages_and_cap() throws Exception {
        ColumnPages p = new ColumnPages(2, 4, (page, c) -> page);
        for (int k = 0; k < 2; k++) {
            try {
                p.get(0, 1, 0, want -> {
                    throw new java.io.IOException("down");
                });
                check(false, "should fail");
            } catch (java.io.IOException e) {
                eq(e.getMessage(), "down");
            }
            eq(p.entries(), 0);
        }
        p.get(0, 1, 0, want -> columnPage(false));
        eq(p.entries(), 0);
        for (long first = 0; first < 20; first++) p.get(first, 1, 0, want -> columnPage(true));
        eq(p.entries(), 4);
    }

    /** many readers: every column of every page is loaded exactly once and everyone gets the page of its position */
    static void column_pages_single_flight_under_contention() throws Exception {
        int cols = 6, pageCount = 40;
        var loaded = new java.util.concurrent.ConcurrentHashMap<List<Object>, Integer>();
        var bad = new java.util.concurrent.atomic.AtomicReference<String>();
        ColumnPages p = new ColumnPages(cols, cols * pageCount, (page, c) -> new Page(page.pieces(), page.rows(), c, 0, 0));
        List<Thread> ts = new ArrayList<>();
        for (int k = 0; k < 8; k++) {
            Random rnd = new Random(k);
            Thread t = new Thread(() -> {
                try {
                    for (int i = 0; i < 2000; i++) {
                        long first = rnd.nextInt(pageCount);
                        int col = rnd.nextInt(cols);
                        Page got = p.get(first, 1, col, want -> {
                            want.stream().forEach(c -> loaded.merge(List.of(first, c), 1, Integer::sum));
                            Thread.sleep(0, 200_000);
                            return new Page(columnPage(true).pieces(), first, 0, 0);
                        });
                        if (got.rows() != first || got.extra() != col) bad.set(first + "/" + col + " got " + got);
                    }
                } catch (Throwable e) {
                    bad.set(e.toString());
                }
            });
            ts.add(t);
            t.start();
        }
        for (Thread t : ts) t.join();
        eq(bad.get(), null);
        eq(loaded.size(), cols * pageCount);
        check(loaded.values().stream().allMatch(n -> n == 1), "each column of a page loaded once");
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
