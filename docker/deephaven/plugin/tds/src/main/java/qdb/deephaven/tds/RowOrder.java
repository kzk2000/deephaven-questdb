package qdb.deephaven.tds;

/** Total order of rows across batches: see {@link TotalOrder}. Must be consistent with ts(i) as first key. */
@FunctionalInterface
public interface RowOrder {
    int compare(RowBatch a, int i, RowBatch b, int j);
}
