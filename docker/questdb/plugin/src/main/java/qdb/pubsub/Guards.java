package qdb.pubsub;

import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Pure decisions of the pub/sub server (no QuestDB types), unit-tested by {@code test/unit/GuardsCheck.java}. */
final class Guards {
    private static final Pattern EXP = Pattern.compile("\"exp\"\\s*:\\s*(\\d+)");

    private Guards() {
    }

    /**
     * Is the hub's table gone or a different one (DROP + CREATE gives a new directory and table id)?
     * @param curDir the current directory name of the table's name, null when no such table exists
     */
    static boolean tableChanged(String hubDir, int hubId, String curDir, int curId) {
        return curDir == null || curId != hubId || !curDir.equals(hubDir);
    }

    /** May one more connection start a handshake? (unauthenticated connections hold only small buffers, but are capped) */
    static boolean admitPending(int pending, int maxPending) {
        return pending < maxPending;
    }

    /** Has a connection that is still not upgraded been open longer than the handshake timeout? */
    static boolean handshakeExpired(long acceptedMillis, long nowMillis, long timeoutMillis) {
        return timeoutMillis > 0 && nowMillis - acceptedMillis >= timeoutMillis;
    }

    /**
     * The {@code exp} of the JWT in an Authorization header, in epoch milliseconds; Long.MAX_VALUE
     * when the credential is no JWT or has none (e.g. a plain Basic user/password). The JWT is either
     * {@code Bearer <jwt>} or the password of {@code Basic base64(user:<jwt>)} (what the HTTP
     * authenticator accepts too). Called after the authenticator verified the signature: only the claim is read.
     */
    static long expiryMillis(String authorization) {
        try {
            String a = authorization.trim();
            String jwt;
            if (a.regionMatches(true, 0, "Bearer ", 0, 7)) {
                jwt = a.substring(7).trim();
            } else if (a.regionMatches(true, 0, "Basic ", 0, 6)) {
                String up = new String(Base64.getDecoder().decode(a.substring(6).trim()), StandardCharsets.UTF_8);
                int c = up.indexOf(':');
                if (c <= 0) {
                    return Long.MAX_VALUE;
                }
                jwt = up.substring(c + 1);
            } else {
                return Long.MAX_VALUE;
            }
            String[] parts = jwt.split("\\.");
            if (parts.length != 3) {
                return Long.MAX_VALUE;
            }
            String payload = new String(Base64.getUrlDecoder().decode(parts[1]), StandardCharsets.UTF_8);
            Matcher m = EXP.matcher(payload);
            return m.find() ? Long.parseLong(m.group(1)) * 1000L : Long.MAX_VALUE;
        } catch (Throwable t) {
            return Long.MAX_VALUE;
        }
    }
}
