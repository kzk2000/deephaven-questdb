package qdb.deephaven;

import io.deephaven.engine.table.Table;
import io.deephaven.engine.table.impl.sources.ring.RingTableTools;
import io.deephaven.engine.table.impl.BlinkTableTools;

import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Entry points (Groovy, Java, or Python via jpy):
 *
 * <pre>
 * blink  = QuestDb.blink("questdb", 9010, "trades", "15m")         // each cycle: that cycle's rows
 * recent = QuestDb.ring("questdb", 9010, "trades", "15m", 200_000) // last N rows
 * all    = QuestDb.appendOnly("questdb", 9010, "trades", "ALL")
 * </pre>
 *
 * One subscription per table per process, shared by every table built from it.
 */
public final class QuestDb {
    private static final Map<String, QuestDbSubscription> SUBS = new ConcurrentHashMap<>();

    private QuestDb() {
    }

    public static QuestDbSubscription subscription(String host, int port, String table, String snapshot,
            long minRefreshMillis) {
        return subscription(host, port, table, snapshot, minRefreshMillis, null);
    }

    /** @param where null or a SYMBOL-column filter, e.g. {@link #symbolFilter}{@code ("symbol", "BTC-USD")} */
    public static QuestDbSubscription subscription(String host, int port, String table, String snapshot,
            long minRefreshMillis, String where) {
        return SUBS.computeIfAbsent(host + ":" + port + "/" + table + "/" + snapshot + "/" + where, k -> {
            try {
                return QuestDbSubscription.start(host, port, table, snapshot, minRefreshMillis, where);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException(e);
            }
        });
    }

    public static Table blink(String host, int port, String table, String snapshot) {
        return blink(host, port, table, snapshot, null);
    }

    public static Table ring(String host, int port, String table, String snapshot, int capacity) {
        return ring(host, port, table, snapshot, capacity, null);
    }

    public static Table appendOnly(String host, int port, String table, String snapshot) {
        return appendOnly(host, port, table, snapshot, null);
    }

    public static Table blink(String host, int port, String table, String snapshot, String where) {
        return subscription(host, port, table, snapshot, 0, where).table();
    }

    public static Table ring(String host, int port, String table, String snapshot, int capacity, String where) {
        return RingTableTools.of(blink(host, port, table, snapshot, where), capacity);
    }

    public static Table appendOnly(String host, int port, String table, String snapshot, String where) {
        return BlinkTableTools.blinkToAppendOnly(blink(host, port, table, snapshot, where));
    }

    /** {@code column IN ('v1','v2',...)} with quotes escaped, for the {@code where} arguments */
    public static String symbolFilter(String column, String... values) {
        StringBuilder sb = new StringBuilder("\"").append(column.replace("\"", "\"\"")).append("\" IN (");
        for (int i = 0; i < values.length; i++) {
            sb.append(i == 0 ? "" : ",").append('\'').append(values[i].replace("'", "''")).append('\'');
        }
        return sb.append(')').toString();
    }

    public static String stats() {
        StringBuilder sb = new StringBuilder();
        SUBS.values().forEach(s -> sb.append(s).append('\n'));
        return sb.toString();
    }

    public static void closeAll() {
        SUBS.values().forEach(QuestDbSubscription::close);
        SUBS.clear();
    }
}
