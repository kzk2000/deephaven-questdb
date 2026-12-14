package qdb.deephaven.tds;

import java.util.ArrayList;
import java.util.List;

/**
 * Pushed batches received before the live index exists (the start sequence counts history meanwhile).
 * Bounded: a start that never finishes must not grow the heap without limit. Not thread safe: guarded
 * by the owner's lock. Pure JDK (unit tested by tds/test.sh).
 */
final class PreBuffer {
    static final long DEFAULT_MAX_ROWS = 2_000_000L;

    private final List<Object[]> batches = new ArrayList<>();
    private final long maxRows;
    private long rows;

    PreBuffer(long maxRows) {
        this.maxRows = maxRows;
    }

    /** @throws IllegalStateException (with a message for the user) when the cap is exceeded; the buffer is then released */
    void add(Object batch, long recv, int n) {
        rows += n;
        if (rows > maxRows) {
            long r = rows;
            clear();
            throw new IllegalStateException("more than " + maxRows + " rows (" + r + ") were pushed while the live table"
                    + " was still starting (history count or key load too slow); raise pre_max_rows or narrow"
                    + " history_seconds / symbols");
        }
        batches.add(new Object[]{batch, recv});
    }

    List<Object[]> batches() {
        return batches;
    }

    long rows() {
        return rows;
    }

    /** releases every held batch */
    void clear() {
        batches.clear();
        ((ArrayList<Object[]>) batches).trimToSize();
        rows = 0;
    }
}
