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

    /** The applied transaction never held still while history was counted: the counts cannot be pinned. */
    public static final class HistoryNotStableException extends IllegalStateException {
        private static final long serialVersionUID = 1L;

        public HistoryNotStableException(String msg) {
            super(msg);
        }
    }

    /**
     * History counted as of exactly one transaction: the plugin's HISTOGRAM returns the bucket counts together
     * with the seqTxn its MVCC-pinned reader sees. {@code seqTxn} is the {@code f0} of the live index: pushed
     * rows with ts below w0 and seq at or below it are already in these counts and are dropped.
     */
    public static Frozen fromPinnedBuckets(
            long start, long w0, long[] bucketStarts, long[] counts, long seqTxn) {
        if (seqTxn < 0) throw new IllegalArgumentException("seqTxn of the history counts is required: " + seqTxn);
        return new Frozen(fromBuckets(start, w0, bucketStarts, counts), seqTxn);
    }

    /**
     * Counts history over [start, w0) exactly as of one transaction. Order invariant (the caller's job, see
     * {@code QuestDbTds.start}): the SUBSCRIBE that feeds the index is started BEFORE the count, so every row
     * committed after the counted transaction is pushed (rows with seq &lt;= f0 and ts &lt; w0 are then dropped as
     * counted); counting first would lose rows committed between the count and the subscribe.
     *
     * <p>Implementation: the plugin's {@code HISTOGRAM} (pinned to its reader's seqTxn, {@link #fromPinnedBuckets};
     * with a symbol filter {@code HISTOGRAM ... WHERE <sym> IN (...)}).
     */
    @FunctionalInterface
    public interface Counter {
        Frozen count(long start, long w0) throws java.io.IOException, InterruptedException;
    }

    /**
     * Counts history for a source that cannot pin its counts: retries {@code build} until the applied
     * transaction held still across it. After {@code attempts} it throws {@link HistoryNotStableException}: an
     * approximation (counts of one transaction labelled with another) would count rows in between twice (once in
     * history, once pushed as late rows) and leave null rows, so there is none. Prefer
     * {@link #fromPinnedBuckets}.
     */
    public static Frozen freezeHistory(
            LongSupplier appliedTxn, Supplier<Bounds> build, int attempts, Runnable pause) {
        for (int a = 0; a < attempts; a++) {
            long before = appliedTxn.getAsLong();
            Bounds counted = build.get();
            if (appliedTxn.getAsLong() == before) return new Frozen(counted, before);
            pause.run();
        }
        throw new HistoryNotStableException(
                "the applied transaction kept moving during " + attempts + " history counts; count history with "
                        + "a pinned transaction (HistoryIndex.fromPinnedBuckets) instead");
    }
}
