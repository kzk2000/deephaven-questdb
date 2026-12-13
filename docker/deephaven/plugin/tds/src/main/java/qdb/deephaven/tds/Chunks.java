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
}
