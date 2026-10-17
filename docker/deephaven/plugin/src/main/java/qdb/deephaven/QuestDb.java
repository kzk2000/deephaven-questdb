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
        return SUBS.computeIfAbsent(host + ":" + port + "/" + table + "/" + snapshot, k -> {
            try {
                return QuestDbSubscription.start(host, port, table, snapshot, minRefreshMillis);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException(e);
            }
        });
    }

    public static Table blink(String host, int port, String table, String snapshot) {
        return subscription(host, port, table, snapshot, 0).table();
    }

    public static Table ring(String host, int port, String table, String snapshot, int capacity) {
        return RingTableTools.of(blink(host, port, table, snapshot), capacity);
    }

    public static Table appendOnly(String host, int port, String table, String snapshot) {
        return BlinkTableTools.blinkToAppendOnly(blink(host, port, table, snapshot));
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
