package qdb.deephaven.tds;

import java.util.ArrayList;
import java.util.List;
import java.util.function.LongSupplier;
import java.util.function.Supplier;

/**
 * History below the first live watermark W0, counted once from QuestDB (port of history_from_buckets /
 * freeze_history). Segment k is [bounds[k], bounds[k+1]) holding cum[k+1] - cum[k] rows.
 */
public final class HistoryIndex {
    private HistoryIndex() {}

    public record Bounds(long[] bounds, long[] cum) {
        public static final Bounds EMPTY_AT_ZERO = new Bounds(new long[] {0}, new long[] {0});

        public Bounds {
            if (bounds.length != cum.length) throw new IllegalArgumentException("bounds/cum length");
        }
    }

    /** History counted at applied transaction {@code f}. */
    public record Frozen(Bounds history, long f) {}

    /**
     * Segments over [start, w0) from (bucketStart, n) pairs sorted by start, as the plugin's HISTOGRAM returns
     * them (epoch aligned: the first may begin before {@code start}, each bucket runs to the next one, the last
     * to w0).
     */
    public static Bounds fromBuckets(long start, long w0, long[] bucketStarts, long[] counts) {
        List<Long> bounds = new ArrayList<>();
        List<Long> cum = new ArrayList<>();
        bounds.add(start);
        cum.add(0L);
        int m = bucketStarts.length;
        for (int k = 0; k < m; k++) {
            long n = counts[k];
            if (n <= 0) continue;
            long lo = Math.max(bucketStarts[k], start);
            if (lo > bounds.getLast()) { // an empty gap before this bucket: zero rows
                bounds.add(lo);
                cum.add(cum.getLast());
            }
            cum.add(cum.getLast() + n);
            long nxt = k + 1 < m ? bucketStarts[k + 1] : w0;
            bounds.add(Math.min(Math.max(nxt, lo), w0));
        }
        if (bounds.getLast() < w0) {
            bounds.add(w0);
            cum.add(cum.getLast());
        }
        return new Bounds(bounds.stream().mapToLong(Long::longValue).toArray(),
                cum.stream().mapToLong(Long::longValue).toArray());
    }

    /**
     * Counts history at a known applied transaction: retries {@code build} until the applied transaction held
     * still across it; after {@code attempts} the first transaction read is returned with the last count (that
     * can only duplicate a late row, never lose one).
     */
    public static Frozen freezeHistory(
            LongSupplier appliedTxn, Supplier<Bounds> build, int attempts, Runnable pause) {
        long first = Long.MIN_VALUE;
        boolean haveFirst = false;
        Bounds last = null;
        for (int a = 0; a < attempts; a++) {
            long before = appliedTxn.getAsLong();
            if (!haveFirst) {
                first = before;
                haveFirst = true;
            }
            last = build.get();
            if (appliedTxn.getAsLong() == before) return new Frozen(last, before);
            pause.run();
        }
        return new Frozen(last, first);
    }
}
