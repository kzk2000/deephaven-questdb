package qdb.pubsub;

import java.util.concurrent.atomic.AtomicReference;

/**
 * Hand-off of one filtered HISTOGRAM from a worker thread to the pub/sub thread that owns the
 * connection. The worker finishes with {@link #complete} (or {@link #fail}); the connection collects
 * the outcome with {@link #take} on its own thread, or abandons it with {@link #cancel} (the
 * connection closed meanwhile). Whatever happens the worker has already released its reader: it
 * holds it only inside {@code Histogram.compute}.
 * <p>
 * States: PENDING -> DONE (worker) -> TAKEN (connection), or -> CANCELLED (connection, from PENDING
 * or DONE; a later complete() then returns false and the result is dropped).
 */
final class HistogramJob {
    enum State {PENDING, DONE, TAKEN, CANCELLED}

    final long requestId;
    final long initialCredit;
    private final AtomicReference<State> state = new AtomicReference<>(State.PENDING);
    private volatile Histogram result;
    private volatile String error;

    HistogramJob(long requestId, long initialCredit) {
        this.requestId = requestId;
        this.initialCredit = initialCredit;
    }

    /** Worker: publishes the result. @return false if the connection abandoned the job (result dropped) */
    boolean complete(Histogram h) {
        result = h;
        return state.compareAndSet(State.PENDING, State.DONE);
    }

    /** Worker: publishes a failure. @return false if the connection abandoned the job */
    boolean fail(String message) {
        error = message;
        return state.compareAndSet(State.PENDING, State.DONE);
    }

    /** Connection thread: true once the worker has published (and not yet taken). */
    boolean isDone() {
        return state.get() == State.DONE;
    }

    /** Worker: polled inside the scan so an abandoned job stops early. */
    boolean isCancelled() {
        return state.get() == State.CANCELLED;
    }

    /** Connection thread: claims the published outcome once. @return false if there is none to claim */
    boolean take() {
        return state.compareAndSet(State.DONE, State.TAKEN);
    }

    /** Connection thread: gives the job up (connection closed). @return false if it was already taken */
    boolean cancel() {
        for (; ; ) {
            State s = state.get();
            if (s == State.TAKEN || s == State.CANCELLED) {
                return false;
            }
            if (state.compareAndSet(s, State.CANCELLED)) {
                result = null;
                return true;
            }
        }
    }

    Histogram result() {
        return result;
    }

    String error() {
        return error;
    }
}
