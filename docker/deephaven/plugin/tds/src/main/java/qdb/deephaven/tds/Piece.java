package qdb.deephaven.tds;

/**
 * Rows of a page: row k of the piece is {@code batch} row {@code idx == null ? off + k : idx[k]}, or a NULL row
 * when that index is negative (a published row QuestDB no longer has). {@code fromHistory}: re-read from QuestDB
 * (as opposed to the RAM-served tail).
 */
public record Piece(RowBatch batch, int[] idx, int off, int n, boolean fromHistory) {
    /** row index into {@link #batch()} of row k of the piece, or -1 for a null row */
    public int row(int k) {
        return idx == null ? off + k : idx[off + k];
    }
}
