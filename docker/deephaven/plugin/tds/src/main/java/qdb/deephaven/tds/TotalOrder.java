package qdb.deephaven.tds;

import java.util.ArrayList;
import java.util.Collection;
import java.util.List;
import java.util.function.IntBinaryOperator;

/**
 * The total order of a table's rows (port of the former Python order_by / tie_order): timestamp, the DEDUP upsert keys,
 * every other scalar column, then array columns by their raw double bits. Rows equal in every column are
 * identical, so their relative order is irrelevant. Positional paging needs an order that is the same on the first
 * read (hot rows sorted here) and on every re-read (QuestDB's ORDER BY + {@link #refineTies}).
 */
public final class TotalOrder {
    private TotalOrder() {}

    /** Column order for ORDER BY: ts, upsert keys, other scalar columns, then array columns. */
    public static List<String> orderBy(
            List<String> columns, List<String> upsertKeys, String tsColumn, Collection<String> arrayColumns) {
        List<String> keys = new ArrayList<>();
        keys.add(tsColumn);
        for (String k : upsertKeys) {
            if (!k.equals(tsColumn)) keys.add(k);
        }
        List<String> out = new ArrayList<>(keys);
        for (String c : columns) {
            if (!keys.contains(c) && !arrayColumns.contains(c)) out.add(c);
        }
        for (String c : columns) {
            if (arrayColumns.contains(c) && !keys.contains(c)) out.add(c);
        }
        return out;
    }

    /** a, then b where a ties */
    public static RowOrder then(RowOrder a, RowOrder b) {
        return (x, i, y, j) -> {
            int c = a.compare(x, i, y, j);
            return c != 0 ? c : b.compare(x, i, y, j);
        };
    }

    /** Orders by the designated timestamp, then by {@code rest} (the other columns). */
    public static RowOrder byTimestampThen(RowOrder rest) {
        return then((x, i, y, j) -> Long.compare(x.ts(i), y.ts(j)), rest);
    }

    /** Lexicographic order of arrays by raw bits (NaN-safe, -0.0 != 0.0; the same for the same bytes). */
    public static int compareBits(double[] a, double[] b) {
        int n = Math.min(a.length, b.length);
        for (int k = 0; k < n; k++) {
            int c = Long.compareUnsigned(Double.doubleToRawLongBits(a[k]), Double.doubleToRawLongBits(b[k]));
            if (c != 0) return c;
        }
        return Integer.compare(a.length, b.length);
    }

    /** {@link #compareBits(double[], double[])} for nested arrays ({@code DOUBLE[][]}). */
    public static int compareBits(double[][] a, double[][] b) {
        if (a == b) return 0;
        if (a == null || b == null) return a == null ? -1 : 1;
        int n = Math.min(a.length, b.length);
        for (int k = 0; k < n; k++) {
            int c = compareBits(a[k], b[k]);
            if (c != 0) return c;
        }
        return Integer.compare(a.length, b.length);
    }

    /**
     * Permutation that orders runs of equal keys (the input is sorted by key) by {@code tiebreak}; null when no
     * run has more than one row. {@code sameKey.applyAsInt(i, i + 1) != 0} means different keys.
     */
    public static int[] tieOrder(int n, IntBinaryOperator sameKey, RowIndexOrder tiebreak) {
        int[] perm = null;
        int i = 0;
        while (i < n) {
            int j = i + 1;
            while (j < n && sameKey.applyAsInt(i, j) == 0) j++;
            if (j - i > 1) {
                if (perm == null) {
                    perm = new int[n];
                    for (int k = 0; k < n; k++) perm[k] = k;
                }
                sortRange(perm, i, j, tiebreak);
            }
            i = j;
        }
        return perm;
    }

    /** compare two row indices of one batch */
    @FunctionalInterface
    public interface RowIndexOrder {
        int compare(int i, int j);
    }

    /**
     * A batch fetched from QuestDB ordered by the scalar columns: puts runs equal on every scalar column in
     * array-tiebreak order. {@code scalar} compares everything except the array columns, {@code full} compares
     * all. Returns the batch itself when already in total order.
     */
    public static RowBatch refineTies(RowBatch b, RowOrder scalar, RowOrder full) {
        int[] perm = tieOrder(b.size(), (i, j) -> scalar.compare(b, i, b, j), (i, j) -> full.compare(b, i, b, j));
        return perm == null ? b : b.select(perm, perm.length);
    }

    // ---- sorting (primitive int merge sort: no boxing) ----------------------------------------

    /** true when rows are in non-decreasing order */
    public static boolean isSorted(RowBatch b, RowOrder o) {
        for (int i = 1; i < b.size(); i++) {
            if (o.compare(b, i - 1, b, i) > 0) return false;
        }
        return true;
    }

    /** Permutation that sorts {@code b} (stable), or null when it already is sorted. */
    public static int[] sortPermutation(RowBatch b, RowOrder o) {
        int n = b.size();
        if (isSorted(b, o)) return null;
        int[] perm = new int[n];
        for (int k = 0; k < n; k++) perm[k] = k;
        sortRange(perm, 0, n, (i, j) -> o.compare(b, i, b, j));
        return perm;
    }

    /** {@code b} in total order (itself when sorted). */
    public static RowBatch sorted(RowBatch b, RowOrder o) {
        int[] perm = sortPermutation(b, o);
        return perm == null ? b : b.select(perm, perm.length);
    }

    private static void sortRange(int[] a, int lo, int hi, RowIndexOrder c) {
        int n = hi - lo;
        if (n < 2) return;
        int[] tmp = new int[n];
        mergeSort(a, tmp, lo, hi, c);
    }

    private static void mergeSort(int[] a, int[] tmp, int lo, int hi, RowIndexOrder c) {
        int n = hi - lo;
        if (n <= 16) {
            for (int i = lo + 1; i < hi; i++) {
                int v = a[i];
                int j = i - 1;
                while (j >= lo && c.compare(a[j], v) > 0) {
                    a[j + 1] = a[j];
                    j--;
                }
                a[j + 1] = v;
            }
            return;
        }
        int mid = (lo + hi) >>> 1;
        mergeSort(a, tmp, lo, mid, c);
        mergeSort(a, tmp, mid, hi, c);
        if (c.compare(a[mid - 1], a[mid]) <= 0) return;
        System.arraycopy(a, lo, tmp, 0, n);
        int i = 0, j = mid - lo, k = lo, iEnd = mid - lo, jEnd = n;
        while (i < iEnd && j < jEnd) {
            a[k++] = c.compare(tmp[j], tmp[i]) < 0 ? tmp[j++] : tmp[i++];
        }
        while (i < iEnd) a[k++] = tmp[i++];
        while (j < jEnd) a[k++] = tmp[j++];
    }
}
