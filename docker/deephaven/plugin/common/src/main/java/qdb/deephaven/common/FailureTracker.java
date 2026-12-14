package qdb.deephaven.common;

/**
 * Failure counting of the push stream's reconnect loop (pure, unit tested by tds/test.sh). The count is
 * reset only when a batch was HANDLED (the handler returned); a handler that throws on every batch must
 * not look healthy, or the backoff never grows and the loud error never fires.
 */
public final class FailureTracker {
    private volatile int failures;

    /** a batch was received AND its handler returned */
    public void batchHandled() {
        failures = 0;
    }

    /** the stream ended or failed again; returns the new count */
    public int failed() {
        return ++failures;
    }

    public int count() {
        return failures;
    }

    /** log loudly at 16, 32, 64 ... failed attempts */
    public static boolean loud(int n) {
        return n >= 10 && (n & (n - 1)) == 0;
    }

    /** reconnect pause: 1, 2, 4, 8, 8 ... s */
    public static long backoffMillis(int n) {
        return Math.min(10_000L, 1000L << Math.min(3, Math.max(0, n - 1)));
    }
}
