package qdb.deephaven.common;

/**
 * What to do when a subscription ended with "subscriber too slow" (pure, JDK only: unit tested by tds/test.sh).
 * <p>
 * The same server message has two causes. A subscriber that is cut off while it streams has delivered rows on
 * that connection: asking again from its last row is right. A resume whose {@code SINCE} snapshot alone is over
 * {@code pubsub.max.pending.rows} gets it before the first batch, and asking again would repeat for ever (the
 * rows since that point only grow, and every try scans them all on the server's one pub/sub thread).
 */
public final class ResumeOverflow {
    public enum Outcome {
        /** the usual way: wait, ask again (resume query) */
        RETRY,
        /** the owner takes the hole and subscribes again with its initial query */
        RESTART,
        /** nothing a retry can fix: the owner's table fails with a message */
        FAIL
    }

    private ResumeOverflow() {
    }

    /**
     * @param tooSlow the stream ended with {@link StreamErrors#isSubscriberTooSlow}
     * @param wasResume the failed connection asked with a resume query
     * @param wasRestart the failed connection asked with the initial query because an earlier resume overflowed
     * @param batchesOnConnection batches this connection delivered before the error
     * @param ownerRestarts the owner can live with a hole (ring / blink table) and starts again with its initial query
     */
    public static Outcome decide(boolean tooSlow, boolean wasResume, boolean wasRestart, long batchesOnConnection,
            boolean ownerRestarts) {
        if (!tooSlow || batchesOnConnection > 0) {
            return Outcome.RETRY; // cut off while streaming: a resume from the last row is right
        }
        if (wasRestart) {
            return Outcome.FAIL; // the initial query itself is over the limit: only a narrower one helps
        }
        if (wasResume) {
            return ownerRestarts ? Outcome.RESTART : Outcome.FAIL;
        }
        return Outcome.RETRY;
    }
}
