package qdb.deephaven.tds;

import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Supplier;

/**
 * At most {@code max} open clients, idle ones kept for reuse (pure JDK, unit tested by tds/test.sh). A waiter
 * re-checks the open count every {@link #RECHECK_MS}: a borrowed client that failed is dropped
 * ({@link #discard}) and offers nothing to wait for, so a plain blocking take would strand the waiter.
 */
final class ClientPool<C extends AutoCloseable> {
    static final long RECHECK_MS = 100;
    private final ArrayBlockingQueue<C> idle;
    private final AtomicInteger open = new AtomicInteger();
    private final int max;
    private final Supplier<C> factory;
    private volatile boolean closed;

    ClientPool(int max, Supplier<C> factory) {
        this.max = max;
        this.idle = new ArrayBlockingQueue<>(max);
        this.factory = factory;
    }

    C borrow() throws InterruptedException {
        while (true) {
            C c = idle.poll();
            if (c != null) {
                return c;
            }
            if (open.incrementAndGet() <= max) {
                try {
                    return factory.get();
                } catch (RuntimeException e) {
                    open.decrementAndGet();
                    throw e;
                }
            }
            open.decrementAndGet();
            c = idle.poll(RECHECK_MS, TimeUnit.MILLISECONDS);
            if (c != null) {
                return c;
            }
        }
    }

    /** a healthy client is kept for reuse, or closed when the pool was closed meanwhile */
    void release(C c) {
        idle.offer(c);
        if (closed) {
            drain();
        }
    }

    /** a failed client is closed and its slot freed */
    void discard(C c) {
        open.decrementAndGet();
        closeQuietly(c);
    }

    /** closes the idle clients now and the borrowed ones when they come back */
    void close() {
        closed = true;
        drain();
    }

    private void drain() {
        C c;
        while ((c = idle.poll()) != null) {
            open.decrementAndGet();
            closeQuietly(c);
        }
    }

    int open() {
        return open.get();
    }

    private static void closeQuietly(AutoCloseable c) {
        try {
            c.close();
        } catch (Throwable ignored) {
        }
    }
}
