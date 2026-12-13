package qdb.pubsub;

import java.nio.charset.StandardCharsets;
import java.util.Base64;

/**
 * Pure-logic checks of {@link Guards}; no QuestDB needed at run time.
 *   test/unit/run.sh <QuestDB runtime dir>
 */
public final class GuardsCheck {
    private static int failures;

    static void eq(String what, Object want, Object got) {
        if (!want.equals(got)) {
            failures++;
            System.out.println("FAIL " + what + ": want " + want + " got " + got);
        }
    }

    static String b64(String s) {
        return Base64.getEncoder().encodeToString(s.getBytes(StandardCharsets.UTF_8));
    }

    static String jwt(String payload) {
        Base64.Encoder e = Base64.getUrlEncoder().withoutPadding();
        return e.encodeToString("{\"alg\":\"HS256\"}".getBytes()) + "." + e.encodeToString(payload.getBytes()) + ".sig";
    }

    public static void main(String[] args) {
        // table identity: dropped, recreated (new dir and/or id), unchanged
        eq("same", false, Guards.tableChanged("trades~7", 7, "trades~7", 7));
        eq("gone", true, Guards.tableChanged("trades~7", 7, null, -1));
        eq("recreated new dir", true, Guards.tableChanged("trades~7", 7, "trades~12", 12));
        eq("recreated same dir new id", true, Guards.tableChanged("trades~7", 7, "trades~7", 9));

        // handshake bookkeeping
        eq("admit below cap", true, Guards.admitPending(63, 64));
        eq("refuse at cap", false, Guards.admitPending(64, 64));
        eq("not yet expired", false, Guards.handshakeExpired(1000, 5999, 5000));
        eq("expired at timeout", true, Guards.handshakeExpired(1000, 6000, 5000));
        eq("timeout 0 = off", false, Guards.handshakeExpired(0, 1_000_000, 0));

        // JWT exp
        String t = jwt("{\"sub\":\"a\",\"exp\":1900000000,\"grp\":[\"x\"]}");
        eq("bearer", 1900000000_000L, Guards.expiryMillis("Bearer " + t));
        eq("bearer lowercase scheme", 1900000000_000L, Guards.expiryMillis("bearer " + t));
        eq("basic wrapped", 1900000000_000L, Guards.expiryMillis("Basic " + b64("alice:" + t)));
        eq("basic wrapped, user without colon in jwt", 1900000000_000L, Guards.expiryMillis("Basic " + b64("a:" + t)));
        eq("basic plain password", Long.MAX_VALUE, Guards.expiryMillis("Basic " + b64("admin:quest")));
        eq("basic password with dots", Long.MAX_VALUE, Guards.expiryMillis("Basic " + b64("admin:a.b.c")));
        eq("basic no colon", Long.MAX_VALUE, Guards.expiryMillis("Basic " + b64("admin")));
        eq("jwt without exp", Long.MAX_VALUE, Guards.expiryMillis("Bearer " + jwt("{\"sub\":\"a\"}")));
        eq("garbage", Long.MAX_VALUE, Guards.expiryMillis("Bearer !!!"));
        eq("unknown scheme", Long.MAX_VALUE, Guards.expiryMillis("Digest x"));
        if (failures > 0) {
            System.out.println(failures + " failure(s)");
            System.exit(1);
        }
        System.out.println("GuardsCheck OK");
    }
}
