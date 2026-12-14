package qdb.deephaven.tds;

/**
 * Row operations of the qdb.pubsub stream ({@code qdb_op}); {@link #PROGRESS} rows are markers (never handed to
 * the index, see {@code qdb.deephaven.common.ProgressMarkers}); {@link #HISTORY} marks rows re-read from QuestDB
 * (internal, never on the wire).
 */
public final class Op {
    public static final int INSERT = 0, UPDATE = 1, UPSERT = 2, SNAPSHOT = 3, PROGRESS = 4, HISTORY = 5;

    private Op() {}
}
