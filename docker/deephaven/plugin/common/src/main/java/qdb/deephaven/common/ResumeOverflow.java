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
    /** what a connection asks for */
    public enum Round {
        /** the initial query, nothing received before */
        INITIAL,
        /** everything since the last row received */
        RESUME,
        /** the initial query again, because a resume was over the limit */
        RESTART
    }

    public enum Outcome {
        /** the usual way: wait, ask again (resume query) */
        RETRY,
        /** a resume cannot succeed: an owner that can live with a hole starts again with its initial query */
        RESTART,
        /** nothing a retry can fix: the owner's table fails with a message */
        FAIL
    }

    private ResumeOverflow() {
    }

    /** @param batches what the connection delivered before it was cut off */
    public static Outcome decide(Round round, long batches) {
        if (batches > 0) {
            return Outcome.RETRY; // cut off while streaming: a resume from the last row is right
        }
        return switch (round) {
            case INITIAL -> Outcome.RETRY;
            case RESUME -> Outcome.RESTART;
            case RESTART -> Outcome.FAIL; // the initial query itself is over the limit: only a narrower one helps
        };
    }
}
