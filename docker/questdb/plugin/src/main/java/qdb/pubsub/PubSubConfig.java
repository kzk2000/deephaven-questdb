package qdb.pubsub;

/**
 * Settings come from system properties ({@code -Dpubsub.port=9010}) or environment
 * variables ({@code QDB_PUBSUB_PORT=9010}); the property wins.
 */
public final class PubSubConfig {
    public final String bindAddress = str("pubsub.bind", "0.0.0.0");
    /** QWP (WebSocket) port for subscriptions; point a QuestDB client at it: {@code ws::addr=host:9010;} */
    public final int port = (int) num("pubsub.port", 9010);
    /** dedup memory horizon, in seconds of row timestamp behind the newest row seen */
    public final long dedupWindowSeconds = num("pubsub.dedup.window.seconds", 600);
    /** a subscriber with more rows than this waiting to be sent is disconnected */
    public final long maxPendingRows = num("pubsub.max.pending.rows", 2_000_000);
    /** cap on rows a single SNAPSHOT may return */
    public final long maxSnapshotRows = num("pubsub.max.snapshot.rows", 5_000_000);
    /** worker threads for filtered HISTOGRAM scans (they run off the pub/sub thread) */
    public final int histogramThreads = (int) Math.max(1, num("pubsub.histogram.threads", 1));
    /** cap on rows one filtered HISTOGRAM may read; over it the query fails (0 = no cap) */
    public final long histogramMaxRows = num("pubsub.histogram.max.rows", 50_000_000);
    /** cap on the (non-empty) buckets one HISTOGRAM may return; over it the query fails */
    public final long histogramMaxBuckets = num("pubsub.histogram.max.buckets", 1_000_000);
    /** per-connection send buffer; one RESULT_BATCH frame must fit */
    public final int sendBufferBytes = (int) num("pubsub.send.buffer.bytes", 4L << 20);
    /** max rows per RESULT_BATCH frame (client may ask for fewer) */
    public final int maxBatchRows = (int) num("pubsub.max.batch.rows", 65_536);
    /** stop scanning WAL for one table after this many rows per loop turn (fairness) */
    public final int maxRowsPerPoll = (int) num("pubsub.max.rows.per.poll", 262_144);
    /** busy-spin this long after the last useful work before parking; 0 = always park */
    public final long spinMicros = num("pubsub.spin.micros", 500);
    /** park duration when idle */
    public final long parkMillis = num("pubsub.park.millis", 1);
    /** drop a table hub this long after its last subscriber left */
    public final long hubIdleMillis = num("pubsub.hub.idle.millis", 60_000);

    /** PROGRESS subscriptions: heartbeat interval when nothing happens (a {@code PROGRESS <ms>} option overrides it) */
    public final long progressIdleMillis = num("pubsub.progress.idle.millis", 1_000);
    /** PROGRESS subscriptions: minimum gap between progress rows caused by transactions that yielded no rows */
    public final long progressMinMillis = num("pubsub.progress.min.millis", 100);

    /** with authentication on, how often live subscribers' credentials and grants are re-checked */
    public final long authRecheckMillis = num("pubsub.auth.recheck.millis", 5_000);

    /** cap on accepted connections that have not completed the WebSocket upgrade and authentication yet */
    public final int maxPendingHandshakes = (int) num("pubsub.max.pending.handshakes", 256);
    public final int maxPendingHandshakesPerAddress = (int) num("pubsub.max.pending.handshakes.per.address", 16);
    /** a connection that has not completed the upgrade this long after accept is closed */
    public final long handshakeTimeoutMillis = num("pubsub.handshake.timeout.millis", 5_000);

    private static String raw(String key) {
        String v = System.getProperty(key);
        if (v == null) {
            v = System.getenv("QDB_" + key.replace('.', '_').toUpperCase());
        }
        return v;
    }

    private static String str(String key, String def) {
        String v = raw(key);
        return v == null || v.isEmpty() ? def : v;
    }

    private static long num(String key, long def) {
        String v = raw(key);
        return v == null || v.isEmpty() ? def : Long.parseLong(v.trim());
    }

    @Override
    public String toString() {
        return "bind=" + bindAddress + ":" + port
                + ", dedupWindowSeconds=" + dedupWindowSeconds
                + ", maxPendingRows=" + maxPendingRows
                + ", maxSnapshotRows=" + maxSnapshotRows
                + ", histogramThreads=" + histogramThreads
                + ", histogramMaxRows=" + histogramMaxRows
                + ", histogramMaxBuckets=" + histogramMaxBuckets
                + ", sendBufferBytes=" + sendBufferBytes
                + ", maxBatchRows=" + maxBatchRows
                + ", progressIdleMillis=" + progressIdleMillis
                + ", progressMinMillis=" + progressMinMillis
                + ", spinMicros=" + spinMicros
                + ", parkMillis=" + parkMillis
                + ", maxPendingHandshakes=" + maxPendingHandshakes
                + ", maxPendingHandshakesPerAddress=" + maxPendingHandshakesPerAddress
                + ", handshakeTimeoutMillis=" + handshakeTimeoutMillis;
    }
}
