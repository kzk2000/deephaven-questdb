package qdb.deephaven.tds;

/** Row operations of the qdb.pubsub stream ({@code qdb_op}); {@link #HISTORY} marks rows re-read from QuestDB. */
public final class Op {
    public static final int INSERT = 0, UPDATE = 1, UPSERT = 2, SNAPSHOT = 3, HISTORY = 4;

    private Op() {}
}
