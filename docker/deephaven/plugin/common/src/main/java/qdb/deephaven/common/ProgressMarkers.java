package qdb.deephaven.common;

import java.util.Arrays;
import java.util.function.IntToLongFunction;
import java.util.function.IntUnaryOperator;

/**
 * Client side of the qdb.pubsub PROGRESS marker ({@code SUBSCRIBE t ... PROGRESS [<ms>]}): a marker is an
 * ordinary row of the stream with {@code qdb_op = 4}, {@code qdb_seq_txn = T} and every table column NULL
 * (the designated timestamp too). It means: every row of this subscription from transactions {@code <= T} has
 * been delivered already; T never decreases and a marker never overtakes queued rows.
 *
 * <p>Clients must split markers off BEFORE anything reads a table column (decoding into chunks, row hashes,
 * resume dedup, SINCE bookkeeping), because every column of a marker row is NULL. Only {@code qdb_op} and
 * {@code qdb_seq_txn} are read for every row. JDK only, so the core tests cover it.
 */
public final class ProgressMarkers {
    /** {@code qdb_op} of a progress marker */
    public static final byte OP_PROGRESS = 4;
    /** suffix for a SUBSCRIBE statement (after any WHERE) */
    public static final String KEYWORD = "PROGRESS";

    private ProgressMarkers() {
    }

    /** {@code " PROGRESS"} or {@code " PROGRESS <ms>"} (ms 10..3,600,000; 0 or negative = the server default) */
    public static String clause(long idleMillis) {
        if (idleMillis <= 0) {
            return " " + KEYWORD;
        }
        return " " + KEYWORD + " " + Math.max(10, Math.min(3_600_000, idleMillis));
    }

    /**
     * Rows of a batch that are data (not markers), in order; {@code null} when there is no marker (all rows are
     * data: the common case allocates nothing). {@code maxMarkerTxn[0]} is set to the highest marker txn of the
     * batch, or left unchanged when there is none. Reads only {@code op} and {@code seq} of each row.
     */
    public static int[] dataRows(int n, IntUnaryOperator op, IntToLongFunction seq, long[] maxMarkerTxn) {
        int[] keep = null;
        int kept = 0;
        for (int r = 0; r < n; r++) {
            boolean marker = op.applyAsInt(r) == OP_PROGRESS;
            if (marker) {
                long t = seq.applyAsLong(r);
                if (t > maxMarkerTxn[0]) {
                    maxMarkerTxn[0] = t;
                }
                if (keep == null) {
                    keep = new int[n];
                    for (int j = 0; j < r; j++) {
                        keep[kept++] = j;
                    }
                }
            } else if (keep != null) {
                keep[kept++] = r;
            }
        }
        return keep == null ? null : Arrays.copyOf(keep, kept);
    }

    /** {@code rows} (null = 0..n-1) as consecutive runs: {lo0, hi0, lo1, hi1, ...} for range-wise decoding */
    public static int[] runs(int[] rows, int n) {
        if (rows == null) {
            return n == 0 ? new int[0] : new int[] {0, n};
        }
        int[] out = new int[2 * rows.length];
        int k = 0;
        for (int i = 0; i < rows.length; ) {
            int j = i + 1;
            while (j < rows.length && rows[j] == rows[j - 1] + 1) {
                j++;
            }
            out[k++] = rows[i];
            out[k++] = rows[j - 1] + 1;
            i = j;
        }
        return Arrays.copyOf(out, k);
    }
}
