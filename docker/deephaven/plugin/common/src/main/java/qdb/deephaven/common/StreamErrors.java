package qdb.deephaven.common;

/** Classification of the hub's end-of-stream error messages (pure, JDK only: unit tested by tds/test.sh). */
public final class StreamErrors {
    /** text of the hub's end-of-stream error for a dropped or recreated table (qdb.pubsub endHub) */
    public static final String TABLE_RECREATED = "table dropped or recreated";

    /** QWP status of a limit error (QwpConstants.STATUS_LIMIT_EXCEEDED in QuestDB 10.3.0) */
    public static final byte STATUS_LIMIT_EXCEEDED = 11;
    /** start of the hub's message when a subscriber has more than {@code pubsub.max.pending.rows} rows queued (QwpConn.onRow) */
    public static final String SUBSCRIBER_TOO_SLOW = "subscriber too slow";

    private StreamErrors() {
    }

    /** true if a server error message says the subscribed table was dropped or recreated */
    public static boolean isTableRecreated(String serverMessage) {
        return serverMessage != null && serverMessage.contains(TABLE_RECREATED);
    }

    /**
     * true if the server cut the subscriber off because more than {@code pubsub.max.pending.rows} rows were
     * queued for it (status LIMIT_EXCEEDED and the "subscriber too slow" message). Also what a resume gets
     * when the rows committed since its {@code SINCE} point exceed that limit: see {@link ResumeOverflow}.
     */
    public static boolean isSubscriberTooSlow(byte status, String serverMessage) {
        return status == STATUS_LIMIT_EXCEEDED && serverMessage != null && serverMessage.contains(SUBSCRIBER_TOO_SLOW);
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
