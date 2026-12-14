package qdb.deephaven.tds;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** QuestDB stand-in: rows (ts, id, val, book), WAL transactions, optional DEDUP on id. */
final class FakeTable {
    final boolean dedup;
    final List<TestBatch.Row> rows = new ArrayList<>(); // dedup: keyed by id
    final Map<Long, TestBatch.Row> byId = new LinkedHashMap<>();
    volatile long txn;
    int queries;
    boolean reverseTies; // adversarial arrival order for rows equal on scalar columns
    final Object mu = new Object();

    FakeTable(boolean dedup) {
        this.dedup = dedup;
    }

    FakeTable() {
        this(true);
    }

    List<TestBatch.Row> all() {
        synchronized (mu) {
            return dedup ? new ArrayList<>(byId.values()) : new ArrayList<>(rows);
        }
    }

    /** rows {ts, id, val} -> the batch the plugin would push */
    TestBatch commit(long[]... in) {
        synchronized (mu) {
            txn++;
            List<TestBatch.Row> out = new ArrayList<>();
            for (long[] r : in) {
                TestBatch.Row nr = new TestBatch.Row(r[0], r[1], r[2], txn, Op.INSERT);
                if (dedup) {
                    TestBatch.Row prev = byId.get(r[1]);
                    if (prev != null && prev.val() == r[2] && prev.ts() == r[0]) continue;
                    if (prev != null) nr = new TestBatch.Row(r[0], r[1], r[2], txn, Op.UPDATE);
                    byId.put(r[1], nr);
                } else {
                    rows.add(nr);
                }
                out.add(nr);
            }
            return TestBatch.of(out);
        }
    }

    /** book rows without DEDUP: {ts, id, val} + book */
    TestBatch commitBook(long ts, long id, double[][] book) {
        synchronized (mu) {
            txn++;
            TestBatch.Row r = new TestBatch.Row(ts, id, 0, txn, Op.INSERT, book);
            rows.add(r);
            return TestBatch.of(List.of(r));
        }
    }

    /** a row QuestDB has but never pushed (a late row whose push is not known yet) */
    void injectSilently(long ts, long id) {
        synchronized (mu) {
            TestBatch.Row r = new TestBatch.Row(ts, id, 0, 0, Op.INSERT);
            if (dedup) byId.put(id, r);
            else rows.add(r);
        }
    }

    void deleteSilently(long id) {
        synchronized (mu) {
            if (dedup) byId.remove(id);
            else rows.removeIf(r -> r.id() == id);
        }
    }

    TestBatch snapshot(long since) {
        List<TestBatch.Row> out = new ArrayList<>();
        for (TestBatch.Row r : all()) {
            if (r.ts() >= since) out.add(new TestBatch.Row(r.ts(), r.id(), r.val(), txn, Op.SNAPSHOT, r.book()));
        }
        return TestBatch.of(out);
    }

    /** ORDER BY the scalar columns only (ties unresolved, optionally reversed) */
    TestBatch fetch(long lo, long hi) {
        synchronized (mu) {
            queries++;
            List<TestBatch.Row> out = new ArrayList<>();
            for (TestBatch.Row r : all()) {
                if (r.ts() >= lo && r.ts() < hi) {
                    out.add(new TestBatch.Row(r.ts(), r.id(), r.val(), -1, Op.HISTORY, r.book()));
                }
            }
            Comparator<TestBatch.Row> c = Comparator.comparingLong(TestBatch.Row::ts)
                    .thenComparingLong(TestBatch.Row::id).thenComparingLong(TestBatch.Row::val);
            if (reverseTies) {
                java.util.Collections.reverse(out);
            }
            out.sort(c); // stable: ties keep the (possibly reversed) arrival order
            return TestBatch.of(out);
        }
    }

    /** history counts in 10 tick buckets below w0, like the former Python prefix */
    HistoryIndex.Bounds history(long w0) {
        List<Long> b = new ArrayList<>(List.of(0L)), c = new ArrayList<>(List.of(0L));
        for (long hi = 10; ; hi += 10) {
            long h = Math.min(hi, w0);
            long lo = b.getLast();
            long n = all().stream().filter(r -> r.ts() >= lo && r.ts() < h).count();
            c.add(c.getLast() + n);
            b.add(h);
            if (h == w0) break;
        }
        return new HistoryIndex.Bounds(b.stream().mapToLong(Long::longValue).toArray(),
                c.stream().mapToLong(Long::longValue).toArray());
    }
}
