package qdb.pubsub;

/** Pure decisions of the pub/sub server (no QuestDB types), unit-tested by {@code test/unit/GuardsCheck.java}. */
final class Guards {
    private Guards() {
    }

    /**
     * Is the hub's table gone or a different one (DROP + CREATE gives a new directory and table id)?
     * @param curDir the current directory name of the table's name, null when no such table exists
     */
    static boolean tableChanged(String hubDir, int hubId, String curDir, int curId) {
        return curDir == null || curId != hubId || !curDir.equals(hubDir);
    }

    /** A pending handshake counts toward the caps only after this long (fresh bursts complete in ms). */
    static final long PENDING_GRACE_MILLIS = 250;

    /**
     * May one more connection start a handshake? (unauthenticated connections hold only small buffers, but are capped)
     * @param pending lingering handshakes in total; @param pendingFromAddress those of the connecting address
     */
    static boolean admitPending(int pending, int pendingFromAddress, int maxPending, int maxPerAddress) {
        return pending < maxPending && pendingFromAddress < maxPerAddress;
    }

    /** Has a connection that is still not upgraded been open longer than the handshake timeout? */
    static boolean handshakeExpired(long acceptedMillis, long nowMillis, long timeoutMillis) {
        return timeoutMillis > 0 && nowMillis - acceptedMillis >= timeoutMillis;
    }

    /**
     * Should a PROGRESS subscriber be sent a progress row now?
     *
     * @param covered        seqTxn the hub has fully processed (and this subscriber's snapshot covers): everything
     *                       up to it that matches the subscriber is already queued behind it
     * @param queuedTxn      seqTxn of the newest row or progress row queued for the subscriber
     * @param progressUnsent the newest queued row is a progress row the socket has not taken yet (never stack them)
     * @param lastRowMs      when the newest row (data or progress) was queued
     * @param lastProgressMs when the newest progress row was queued
     * @param minMs          minimum gap between two progress rows triggered by passing transactions
     * @param idleMs         heartbeat: a progress row at least this often even when nothing happens
     */
    static boolean progressDue(long covered, long queuedTxn, boolean progressUnsent, long nowMs, long lastRowMs,
                               long lastProgressMs, long minMs, long idleMs) {
        if (progressUnsent) {
            return false;
        }
        if (covered > queuedTxn) {
            return nowMs - lastProgressMs >= minMs;   // transactions passed that produced nothing for this subscriber
        }
        return nowMs - Math.max(lastRowMs, lastProgressMs) >= idleMs;   // idle heartbeat
    }

    /**
     * The expiry in epoch milliseconds from the claims the authenticator already parsed and verified
     * ({@code Jwt.Claims.expSeconds}); Long.MAX_VALUE when there are none (a plain admin user/password, or
     * a value that would overflow).
     */
    static long expiryMillis(long expSeconds) {
        return expSeconds < 0 || expSeconds > Long.MAX_VALUE / 1000L ? Long.MAX_VALUE : expSeconds * 1000L;
    }

    /** True if reading {@code next} more rows after {@code scanned} would pass the cap (cap <= 0 = no cap). */
    static boolean rowCapExceeded(long scanned, long next, long cap) {
        return cap > 0 && (next > cap - scanned);
    }
}
