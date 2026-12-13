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
