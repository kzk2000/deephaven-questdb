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

    private static boolean throwsParse(String sql) {
        try {
            Subscribe.parse(sql);
            return false;
        } catch (IllegalArgumentException e) {
            return true;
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
        // PROGRESS: progressDue(covered, queuedTxn, progressUnsent, now, lastRowMs, lastProgressMs, minMs, idleMs)
        eq("idle: nothing yet", false, Guards.progressDue(10, 10, false, 1500, 1000, 1000, 100, 1000));
        eq("idle: heartbeat due", true, Guards.progressDue(10, 10, false, 2000, 1000, 1000, 100, 1000));
        eq("idle: a row resets the heartbeat", false, Guards.progressDue(10, 10, false, 2500, 1900, 1000, 100, 1000));
        eq("txns passed, rate limited", false, Guards.progressDue(12, 10, false, 1050, 1000, 1000, 100, 1000));
        eq("txns passed, due", true, Guards.progressDue(12, 10, false, 1100, 1000, 1000, 100, 1000));
        eq("never stack unsent markers", false, Guards.progressDue(12, 10, true, 9000, 1000, 1000, 100, 1000));
        eq("rows queued through covered: no marker", false, Guards.progressDue(12, 12, false, 1200, 1190, 1000, 100, 1000));

        // SUBSCRIBE ... PROGRESS parsing
        eq("no progress", -1L, Subscribe.parse("SUBSCRIBE trades").progressMillis);
        eq("progress default", 0L, Subscribe.parse("SUBSCRIBE trades PROGRESS").progressMillis);
        eq("progress ms", 250L, Subscribe.parse("subscribe trades snapshot 15m progress 250;").progressMillis);
        Subscribe w = Subscribe.parse("SUBSCRIBE trades SINCE 5 WHERE symbol IN ('a','b') PROGRESS 500");
        eq("progress after where", 500L, w.progressMillis);
        eq("where kept", 2, w.filterValues.size());
        eq("since kept", 5L, w.sinceTicks);
        eq("progress tab separated", 70L, Subscribe.parse("SUBSCRIBE t\tPROGRESS\t\t70").progressMillis);
        eq("progress digits only is no option", true, throwsParse("SUBSCRIBE t 500"));
        eq("progress word glued to a token", true, throwsParse("SUBSCRIBE t xPROGRESS"));
        // the old regex backtracked quadratically on whitespace runs: 100k spaces took ~10 s on the one pub/sub thread
        for (String tail : new String[]{"x", "PROGRESS x", "PROGRESS 5 x", "PROGRESS 5;"}) {
            long t0 = System.nanoTime();
            throwsParse("SUBSCRIBE t " + " ".repeat(100_000) + tail);
            eq("long whitespace run parses fast (" + tail + ")", true, (System.nanoTime() - t0) < 1_000_000_000L);
        }
        long t1 = System.nanoTime();
        eq("long run before PROGRESS", 0L, Subscribe.parse("SUBSCRIBE t" + " ".repeat(500_000) + "PROGRESS").progressMillis);
        eq("long run before PROGRESS n", 25L, Subscribe.parse("SUBSCRIBE t" + " ".repeat(500_000) + "PROGRESS" + " ".repeat(500_000) + "25").progressMillis);
        eq("1 MiB statements parse fast", true, (System.nanoTime() - t1) < 1_000_000_000L);
        eq("table named progress", "progress", Subscribe.parse("SUBSCRIBE progress").table);
        eq("table named progress, option", 0L, Subscribe.parse("SUBSCRIBE progress PROGRESS").progressMillis);
        eq("quoted value ending in progress", -1L, Subscribe.parse("SUBSCRIBE t WHERE s = 'x PROGRESS'").progressMillis);
        try {
            Subscribe.parse("SUBSCRIBE t PROGRESS 5");
            eq("progress ms too small rejected", true, false);
        } catch (IllegalArgumentException expected) {
        }
        // HISTOGRAM ... WHERE: the clause goes through SUBSCRIBE's parser
        eq("where finds clause", true, Subscribe.findWhere("HISTOGRAM t FROM 1 TO 2 BUCKET 1 WHERE s IN ('a')") > 0);
        eq("where absent", -1, Subscribe.findWhere("HISTOGRAM t FROM 1 TO 2 BUCKET 1"));
        eq("where inside quotes ignored", -1, Subscribe.findWhere("HISTOGRAM t FROM 1 TO 2 BUCKET 1 'x where y'"));
        Subscribe hf = Subscribe.parseFilterClause("sym IN ('BTC-USD', 'it''s' ,\"x\")".replace("\"x\"", "'x'"));
        eq("clause column", "sym", hf.filterColumn);
        eq("clause values", java.util.List.of("BTC-USD", "it's", "x"), hf.filterValues);
        eq("clause eq form", java.util.List.of("a"), Subscribe.parseFilterClause("sym = 'a'").filterValues);
        eq("clause quoted column", "my col", Subscribe.parseFilterClause("\"my col\" IN ('a')").filterColumn);
        for (String bad : new String[]{"", "sym", "sym IN ()", "sym IN ('a'", "sym IN (a)", "sym LIKE 'a'", "sym IN ('a') junk", "sym = 'a' 'b'"}) {
            try {
                Subscribe.parseFilterClause(bad);
                eq("bad clause rejected: " + bad, true, false);
            } catch (IllegalArgumentException expected) {
            }
        }
        // filtered HISTOGRAM row cap: rowCapExceeded(scanned, next, cap)
        eq("cap: under", false, Guards.rowCapExceeded(10, 5, 100));
        eq("cap: exactly at", false, Guards.rowCapExceeded(95, 5, 100));
        eq("cap: one over", true, Guards.rowCapExceeded(96, 5, 100));
        eq("cap: single bucket over", true, Guards.rowCapExceeded(0, 101, 100));
        eq("cap 0 = off", false, Guards.rowCapExceeded(Long.MAX_VALUE / 2, Long.MAX_VALUE / 4, 0));
        eq("cap: no overflow near max", true, Guards.rowCapExceeded(Long.MAX_VALUE - 1, 5, Long.MAX_VALUE));
        // filtered HISTOGRAM hand-off (worker -> connection)
        HistogramJob j = new HistogramJob(7, 0);
        eq("job: pending is not done", false, j.isDone());
        eq("job: take before done", false, j.take());
        Histogram hh = null; // the hand-off never looks inside (Histogram needs QuestDB classes at run time)
        eq("job: complete", true, j.complete(hh));
        eq("job: done", true, j.isDone());
        eq("job: take once", true, j.take());
        eq("job: take twice", false, j.take());
        eq("job: cancel after take", false, j.cancel());
        j = new HistogramJob(8, 0);
        eq("job: cancel while pending", true, j.cancel());
        eq("job: cancelled flag (worker polls)", true, j.isCancelled());
        eq("job: late complete dropped", false, j.complete(hh));
        eq("job: late fail dropped", false, j.fail("x"));
        eq("job: never done after cancel", false, j.isDone());
        eq("job: nothing to take after cancel", false, j.take());
        eq("job: result released", true, j.result() == null);
        j = new HistogramJob(9, 0);
        j.complete(hh);
        eq("job: cancel after done discards", true, j.cancel());
        eq("job: take after cancel", false, j.take());
        j = new HistogramJob(10, 0);
        eq("job: fail", true, j.fail("boom"));
        eq("job: fail taken", true, j.take());
        eq("job: error text", "boom", j.error());
        if (failures > 0) {
            System.out.println(failures + " failure(s)");
            System.exit(1);
        }
        System.out.println("GuardsCheck OK");
    }
}
