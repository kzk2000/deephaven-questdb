package qdb.deephaven.tds;

/**
 * A page read with only some columns ({@link ColumnPages}) needs one it did not fetch: to order rows with equal
 * timestamps ({@code tie}) or to compare row keys with late rows. The page is read again with every column.
 */
final class MissingColumnsException extends RuntimeException {
    private static final long serialVersionUID = 1L;
    final boolean tie;

    MissingColumnsException(boolean tie) {
        super(tie ? "rows with equal timestamps: their order needs every column" : "late rows: their keys are needed",
                null, false, false);
        this.tie = tie;
    }
}
