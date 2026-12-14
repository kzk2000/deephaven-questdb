package qdb.deephaven.tds;

import java.util.List;

/**
 * A columnar batch of rows, opaque to the index: the implementation holds the real columns (Deephaven chunks,
 * arrays, ...). The index only needs the designated timestamp, the stream metadata, an identity key and the
 * structural operations below. Instances must be immutable once handed to the index (the index keeps
 * references; slices may be views).
 */
public interface RowBatch {
    int size();

    /** designated timestamp in ticks of the table's unit */
    long ts(int i);

    /** {@link Op} of the row (HISTORY for rows read from QuestDB) */
    int op(int i);

    /** WAL transaction of a pushed row, or a negative value when unknown (history reads) */
    long seq(int i);

    /**
     * Identity of the row for late-row exclusion and update collapsing: the DEDUP upsert keys when the table
     * has them, otherwise any value with equals/hashCode that is equal for rows identical in every column
     * (e.g. a content hash). Only called for late rows, for re-read cut rows with exclusions and for batches
     * containing updates, so it may allocate.
     */
    Object key(int i);

    /**
     * 64-bit hash of {@link #key} for the {@link KeyStore} (called for every pushed row when the store is on, so
     * implementations should hash the key cells directly, without boxing). Must be equal for equal keys across
     * batches and across the stream / query paths. The default spreads {@code key(i).hashCode()}, which has only
     * 32 bits of entropy: fine for tests, not for millions of keys.
     */
    default long keyHash(int i) {
        long h = key(i).hashCode() * 0x9E3779B97F4A7C15L;
        return h ^ (h >>> 29);
    }

    /** rows [off, off + n): a view or a copy */
    RowBatch slice(int off, int n);

    /** rows idx[0..n) in that order (gather) */
    RowBatch select(int[] idx, int n);

    /** the rows of {@code parts[0..n)} (all of this implementation's type) one after the other */
    RowBatch concat(List<RowBatch> parts);
}
