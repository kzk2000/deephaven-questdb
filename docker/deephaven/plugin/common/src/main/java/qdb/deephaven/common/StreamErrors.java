package qdb.deephaven.common;

/** Classification of the hub's end-of-stream error messages (pure, JDK only: unit tested by tds/test.sh). */
public final class StreamErrors {
    /** text of the hub's end-of-stream error for a dropped or recreated table (qdb.pubsub endHub) */
    public static final String TABLE_RECREATED = "table dropped or recreated";

    private StreamErrors() {
    }

    /** true if a server error message says the subscribed table was dropped or recreated */
    public static boolean isTableRecreated(String serverMessage) {
        return serverMessage != null && serverMessage.contains(TABLE_RECREATED);
    }

    /** the {@link FatalStreamException} in a throwable's cause chain, or null */
    public static FatalStreamException fatalOf(Throwable t) {
        for (int i = 0; t != null && i < 10; i++, t = t.getCause()) {
            if (t instanceof FatalStreamException f) {
                return f;
            }
        }
        return null;
    }
}
