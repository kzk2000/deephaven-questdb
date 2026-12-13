package qdb.pubsub;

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

    public static void main(String[] args) {
        // table identity: dropped, recreated (new dir and/or id), unchanged
        eq("same", false, Guards.tableChanged("trades~7", 7, "trades~7", 7));
        eq("gone", true, Guards.tableChanged("trades~7", 7, null, -1));
        eq("recreated new dir", true, Guards.tableChanged("trades~7", 7, "trades~12", 12));
        eq("recreated same dir new id", true, Guards.tableChanged("trades~7", 7, "trades~7", 9));

        // handshake bookkeeping
        eq("admit below cap", true, Guards.admitPending(255, 0, 256, 16));
        eq("refuse at cap", false, Guards.admitPending(256, 0, 256, 16));
        eq("admit below per-address cap", true, Guards.admitPending(20, 15, 256, 16));
        eq("refuse at per-address cap", false, Guards.admitPending(20, 16, 256, 16));
        eq("not yet expired", false, Guards.handshakeExpired(1000, 5999, 5000));
        eq("expired at timeout", true, Guards.handshakeExpired(1000, 6000, 5000));
        eq("timeout 0 = off", false, Guards.handshakeExpired(0, 1_000_000, 0));

        // JWT exp (from the authenticator's verified claims)
        eq("exp seconds", 1900000000_000L, Guards.expiryMillis(1900000000L));
        eq("no exp", Long.MAX_VALUE, Guards.expiryMillis(-1));
        eq("exp overflow", Long.MAX_VALUE, Guards.expiryMillis(Long.MAX_VALUE));
        if (failures > 0) {
            System.out.println(failures + " failure(s)");
            System.exit(1);
        }
        System.out.println("GuardsCheck OK");
    }
}
