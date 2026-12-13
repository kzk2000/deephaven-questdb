package qdb.deephaven.tds;

import java.util.Arrays;
import java.util.List;

/** Append-only list of row batches addressed by row offset (hot RANGE rows, LATE rows). */
final class Chunks {
    private RowBatch[] batches = new RowBatch[4];
    private int[] starts = new int[4];
    private int n;
    private int count;

    int count() {
        return count;
    }

    void add(RowBatch b) {
        int size = b.size();
        if (size == 0) return;
        if (n == batches.length) {
            batches = Arrays.copyOf(batches, n * 2);
            starts = Arrays.copyOf(starts, n * 2);
        }
        batches[n] = b;
        starts[n] = count;
        n++;
        count += size;
    }

    /** pieces covering rows [lo, lo + k) */
    void collect(int lo, int k, boolean history, List<Piece> out) {
        int i = Arrays.binarySearch(starts, 0, n, lo);
        if (i < 0) i = -i - 2;
        int pos = lo, end = lo + k;
        while (pos < end) {
            RowBatch b = batches[i];
            int off = pos - starts[i];
            int take = Math.min(b.size() - off, end - pos);
            out.add(new Piece(b, null, off, take, history));
            pos += take;
            i++;
        }
    }

    /** true when some row has timestamp {@code ts} and key {@code key} (rows are in ts order) */
    boolean contains(long ts, Object key) {
        for (int b = 0; b < n; b++) {
            RowBatch rb = batches[b];
            int lo = 0, hi = rb.size();
            while (lo < hi) {
                int m = (lo + hi) >>> 1;
                if (rb.ts(m) < ts) lo = m + 1;
                else hi = m;
            }
            for (int i = lo; i < rb.size() && rb.ts(i) == ts; i++) {
                if (key.equals(rb.key(i))) return true;
            }
        }
        return false;
    }

    /**
     * Sparse position index: appends to {@code outTs} / {@code outPos} the first row of every run of equal
     * timestamps that starts at least {@code every} rows after the previous anchor (the first anchor is at least
     * {@code every} rows in). {@code pos} is the first position holding that timestamp.
     */
    void anchors(int every, LongBuf outTs, LongBuf outPos) {
        long lastPos = 0;
        long prevTs = Long.MIN_VALUE;
        boolean first = true;
        long pos = 0;
        for (int b = 0; b < n; b++) {
            RowBatch rb = batches[b];
            for (int i = 0, m = rb.size(); i < m; i++, pos++) {
                long t = rb.ts(i);
                if (!first && t != prevTs && pos - lastPos >= every) {
                    outTs.add(t);
                    outPos.add(pos);
                    lastPos = pos;
                }
                prevTs = t;
                first = false;
            }
        }
    }

    /** minimal growable long list */
    static final class LongBuf {
        long[] a = new long[8];
        int n;

        void add(long v) {
            if (n == a.length) a = Arrays.copyOf(a, n * 2);
            a[n++] = v;
        }

        long[] toArray() {
            return Arrays.copyOf(a, n);
        }
    }
}
