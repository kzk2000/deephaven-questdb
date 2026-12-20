package qdb.deephaven.common;

import io.deephaven.internal.log.LoggerFactory;
import io.deephaven.io.logger.Logger;
import io.questdb.client.cutlass.qwp.client.QwpColumnBatch;
import io.questdb.client.cutlass.qwp.client.QwpColumnBatchHandler;
import io.questdb.client.cutlass.qwp.client.QwpQueryClient;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.Supplier;

/**
 * The connection side of a QuestDB push subscription ({@code qdb.pubsub}, QWP egress): connects
 * (bearer token from {@link QdbToken#get()} on every connect), runs the {@code SUBSCRIBE ...}
 * statement, hands every pushed batch to a {@link Handler} on the receiving thread, and keeps the
 * stream alive: reconnect backoff 1, 2, 4, 8 s, an error log every 2^n failed attempts from 16, a
 * stall watchdog ({@code -Dqdb.stall.seconds}, default 30) that cancels a stream silent that long.
 * What a (re)subscribe asks for is the owner's business: {@code resumeQuery} is asked before every
 * reconnect (null = the initial query again).
 * <p>
 * Used by the push tables ({@code qdb-deephaven-push.jar}) and the TableDataService
 * ({@code qdb-deephaven-tds.jar}).
 */
public final class PushStream implements AutoCloseable {
    private static final Logger log = LoggerFactory.getLogger(PushStream.class);

    public interface Handler {
        /** a new connection is up, before its first batch */
        default void onConnected() {
        }

        /** the last stream problem changed (null = a batch arrived again); for owners that publish it */
        default void onProblem(String problem) {
        }

        /**
         * The server ended the stream because the table was dropped or recreated: what the owner
         * holds (resume position, row counts) belongs to a table that no longer exists. Called on the
         * stream thread before the next (re)subscribe; an owner that cannot continue closes the stream.
         * A resumeQuery that then returns null resubscribes with the initial query.
         */
        default void onTableRecreated() {
        }

        /**
         * A resume asked for more rows than the server queues for one subscriber
         * ({@code pubsub.max.pending.rows}) and can never succeed: the rows between the last one received and
         * the snapshot of the initial query are lost. Called on the stream thread. Return true to subscribe
         * again with the initial query (the owner has dropped its resume state and tells its user what was
         * skipped), false to end the stream with a {@link FatalStreamException} (the owner's table fails; its
         * {@code onFatal} follows). The default fails: a table that must not have a hole cannot continue.
         */
        default boolean onResumeTooLarge() {
            return false;
        }

        /**
         * The handler threw {@link FatalStreamException}: nothing a retry can fix (a column was dropped or
         * retyped). Called once on the stream thread after the one ERROR log, before the stream closes;
         * {@code lastProblem} is already set. The owner marks itself failed (re-create the table).
         */
        default void onFatal(String message) {
        }

        /**
         * one pushed batch, on the stream thread; an exception ends the stream (and is retried, with
         * backoff), a {@link FatalStreamException} ends it for good
         */
        void onBatch(QwpColumnBatch b);
    }

    private final String host;
    private final int port;
    private final String name;
    private final String initialQuery;
    private final Supplier<String> resumeQuery;
    private final Handler handler;
    private final Thread thread;
    private final Thread watchdog;
    private final CountDownLatch ready = new CountDownLatch(1);
    private final long stallMillis = Long.getLong("qdb.stall.seconds", 30L) * 1000L;
    private volatile boolean closed;
    private volatile Runnable onClose;
    private volatile QwpQueryClient client;
    private volatile Throwable startFailure;
    private volatile boolean firstBatchDone;
    private final FailureTracker failures = new FailureTracker();
    private volatile long lastActivityNanos = System.nanoTime();
    private volatile long lastBatchNanos = System.nanoTime();

    public final AtomicLong batches = new AtomicLong();
    public final AtomicLong resubscribes = new AtomicLong();
    /** streams cancelled because nothing arrived for the stall time (hub stuck, half-open socket) */
    public final AtomicLong stalls = new AtomicLong();
    /** the last stream end or connect failure (null after a batch arrives again) */
    private volatile String lastProblem;

    public String lastProblem() {
        return lastProblem;
    }

    private void setProblem(String p) {
        lastProblem = p;
        handler.onProblem(p);
    }

    public PushStream(String host, int port, String name, String initialQuery, Supplier<String> resumeQuery,
            Handler handler) {
        this.host = host;
        this.port = port;
        this.name = name;
        this.initialQuery = initialQuery;
        this.resumeQuery = resumeQuery;
        this.handler = handler;
        this.thread = new Thread(this::run, "questdb-sub-" + name);
        this.thread.setDaemon(true);
        this.watchdog = new Thread(this::watchdog, "questdb-sub-watchdog-" + name);
        this.watchdog.setDaemon(true);
    }

    /**
     * Starts the threads and waits until the first batch was handled; throws when it cannot be
     * (rejected credentials, a failing handler, more than 20 failed connects, no batch in 30 s).
     */
    public PushStream start() throws InterruptedException {
        thread.start();
        watchdog.start();
        if (!ready.await(30, TimeUnit.SECONDS)) {
            close();
            throw new IllegalStateException("no schema from " + host + ":" + port + " for " + name);
        }
        if (startFailure != null) {
            close();
            throw new IllegalStateException("subscribe failed: " + startFailure.getMessage(), startFailure);
        }
        return this;
    }

    /**
     * The handler's way to say "I understood the stream" (schema known) early, from inside
     * {@code onBatch}, so {@link #start} returns before the first batch is fully processed (a
     * handler may wait for something {@code start}'s caller creates afterwards). Called
     * automatically after the first batch otherwise.
     */
    public void markReady() {
        if (!firstBatchDone) {
            firstBatchDone = true;
            ready.countDown();
        }
    }

    public boolean isClosed() {
        return closed;
    }

    /** runs once when this stream closes */
    public void onClose(Runnable r) {
        onClose = r;
        if (closed) {
            r.run();
        }
    }

    /** Milliseconds since the last pushed batch (any batch, also an empty one). */
    public long millisSinceLastBatch() {
        return (System.nanoTime() - lastBatchNanos) / 1_000_000L;
    }

    @Override
    public void close() {
        closed = true;
        Runnable r = onClose;
        if (r != null) {
            onClose = null;
            r.run();
        }
        watchdog.interrupt();
        QwpQueryClient c = client;
        if (c != null) {
            abort(c);
        }
        thread.interrupt();
    }

    private void watchdog() {
        while (!closed) {
            sleepQuietly(Math.max(1000, Math.min(5000, stallMillis / 4)));
            QwpQueryClient c = client;
            if (closed || c == null || stallMillis <= 0) {
                continue;
            }
            long silent = (System.nanoTime() - lastActivityNanos) / 1_000_000L;
            if (silent > stallMillis) {
                stalls.incrementAndGet();
                setProblem("no data for " + silent + " ms");
                log.warn().append("questdb subscription to ").append(name).append(" silent for ").append(silent)
                        .append(" ms; reconnecting").endl();
                lastActivityNanos = System.nanoTime(); // one cancel per stall
                abort(c);
            }
        }
    }

    /** ends a stream from outside its thread; the run loop notices and reconnects (or exits when closed) */
    private static void abort(QwpQueryClient c) {
        try {
            c.cancel();
        } catch (Throwable ignored) {
        }
        try {
            c.close();
        } catch (Throwable ignored) {
        }
    }

    private void run() {
        String query = initialQuery;
        boolean resume = false;  // the query of this round is a resume query
        boolean restart = false; // ... or the initial query after a resume that overflowed
        boolean restartInitial = false; // set when the connection that just ended overflowed on a resume
        while (!closed) {
            try (QwpQueryClient c = QwpQueryClient.newPlainText(host, port)) {
                client = c;
                // the client would reconnect by itself and send the original query again: its snapshot would arrive
                // a second time, unknown to the resume filter. Reconnecting is this loop's job.
                c.withFailover(false);
                String token = QdbToken.get();
                if (token != null) {
                    c.withBearerToken(token);
                }
                c.connect();
                handler.onConnected();
                lastActivityNanos = System.nanoTime();
                final String q = query;
                final Throwable[] failure = new Throwable[1];
                final boolean[] recreated = new boolean[1];
                final boolean[] tooSlow = new boolean[1];
                final long batchesBefore = batches.get();
                c.execute(q, new QwpColumnBatchHandler() {
                    @Override
                    public void onBatch(QwpColumnBatch b) {
                        lastActivityNanos = lastBatchNanos = System.nanoTime();
                        batches.incrementAndGet();
                        try {
                            handler.onBatch(b);
                        } catch (Throwable t) {
                            failure[0] = t;
                            throw t;
                        }
                        // only a HANDLED batch counts as healthy: a handler that throws on every batch
                        // must keep the backoff growing and the 2^n error firing
                        setProblem(null);
                        failures.batchHandled();
                        markReady();
                    }

                    @Override
                    public void onEnd(long totalRows) {
                    }

                    @Override
                    public void onError(byte status, String message) {
                        failure[0] = new IllegalStateException("QuestDB: " + message);
                        recreated[0] = StreamErrors.isTableRecreated(message);
                        tooSlow[0] = StreamErrors.isSubscriberTooSlow(status, message);
                    }
                });
                if (failure[0] != null && !firstBatchDone) {
                    startFailure = failure[0];
                    ready.countDown();
                    return;
                }
                FatalStreamException fatal = failure[0] == null ? null : StreamErrors.fatalOf(failure[0]);
                if (fatal != null && !closed) {
                    fatal(fatal);
                    return;
                }
                ResumeOverflow.Outcome overflow = tooSlow[0] && !closed
                        ? ResumeOverflow.decide(true, resume, restart, batches.get() - batchesBefore, true)
                        : ResumeOverflow.Outcome.RETRY;
                if (overflow == ResumeOverflow.Outcome.RESTART && !ownerRestarts()) {
                    overflow = ResumeOverflow.Outcome.FAIL;
                }
                if (overflow == ResumeOverflow.Outcome.FAIL) {
                    fatal(new FatalStreamException(restart
                            ? "the initial query of " + name + " alone returns more rows than the server queues for one"
                            + " subscriber (pubsub.max.pending.rows): use a shorter snapshot or a filter and re-run"
                            + " the notebook"
                            : "more rows were committed to " + name + " than the server can resend since the last row"
                            + " this table received (pubsub.max.pending.rows): the table would have a hole; re-run"
                            + " the notebook to create it again"));
                    return;
                }
                if (!closed) {
                    setProblem(failure[0] == null ? "stream closed" : String.valueOf(failure[0].getMessage()));
                    log.warn().append("questdb subscription ended for ").append(name).append(": ")
                            .append(lastProblem).endl();
                }
                if (recreated[0] && !closed) {
                    handler.onTableRecreated();
                }
                if (overflow == ResumeOverflow.Outcome.RESTART && !closed) {
                    restartInitial = true; // the owner dropped its resume state in ownerRestarts()
                    setProblem("rows committed while disconnected were skipped (more than pubsub.max.pending.rows):"
                            + " resubscribed with the initial query");
                }
            } catch (Throwable t) {
                if (closed) {
                    return;
                }
                FatalStreamException fatal = StreamErrors.fatalOf(t);
                if (fatal != null) {
                    if (!firstBatchDone && ready.getCount() > 0) {
                        startFailure = fatal;
                        ready.countDown();
                    } else {
                        fatal(fatal);
                    }
                    return;
                }
                boolean authFailed = String.valueOf(t.getMessage()).contains("401");
                if (!firstBatchDone && ready.getCount() > 0 && (authFailed || resubscribes.get() > 20)) {
                    if (authFailed) {
                        t = new IllegalStateException("QuestDB rejected the credentials (set QDB_TOKEN or QDB_TOKEN_FILE)", t);
                    }
                    startFailure = t;
                    ready.countDown();
                    return;
                }
                setProblem(String.valueOf(t));
                log.warn().append("questdb subscription error for ").append(name).append(": ").append(t).endl();
            } finally {
                client = null;
            }
            if (closed) {
                return;
            }
            resubscribes.incrementAndGet();
            final int n = failures.failed();
            if (FailureTracker.loud(n)) { // 16, 32, ...: still failing, say so loudly
                log.error().append("questdb subscription to ").append(name).append(" cannot resume after ")
                        .append(n).append(" attempts (last: ").append(lastProblem).append("); still retrying").endl();
            }
            // a restart does not wait: the server just answered, and rows committed meanwhile may be missed as well
            // (it cannot loop: a restart that overflows again is fatal)
            if (!restartInitial) {
                sleepQuietly(FailureTracker.backoffMillis(n));
            }
            lastActivityNanos = System.nanoTime();
            if (restartInitial) {
                restartInitial = false;
                query = initialQuery;
                resume = false;
                restart = true;
                continue;
            }
            String r = resumeQuery.get();
            query = r == null ? initialQuery : r;
            resume = r != null;
            restart = false;
        }
    }

    /** asks the owner whether it takes the hole of an overflowed resume; a failing owner fails the stream */
    private boolean ownerRestarts() {
        try {
            return handler.onResumeTooLarge();
        } catch (Throwable t) {
            log.warn().append("questdb subscription to ").append(name).append(": onResumeTooLarge failed: ").append(t).endl();
            return false;
        }
    }

    /** a failure no retry fixes: one ERROR, the owner is told, the stream closes (runs on the stream thread) */
    private void fatal(FatalStreamException f) {
        setProblem(f.getMessage());
        log.error().append("questdb subscription to ").append(name).append(" stopped for good: ")
                .append(f.getMessage()).endl();
        try {
            handler.onFatal(f.getMessage());
        } catch (Throwable ignored) {
        }
        close();
    }

    private static void sleepQuietly(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
    }
}
