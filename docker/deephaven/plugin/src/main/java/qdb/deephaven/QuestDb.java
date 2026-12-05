package qdb.deephaven;

import io.deephaven.engine.table.Table;
import io.deephaven.engine.table.impl.sources.ring.RingTableTools;
import io.deephaven.engine.table.impl.BlinkTableTools;

import java.util.ArrayList;
import java.util.Map;
import java.util.Set;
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
 * Sharing: {@link #blink} tables of the same (host, port, table, snapshot, filter) share one live
 * subscription, so a notebook re-run gets the same table back (a blink table holds only the current
 * cycle's rows: there is nothing a snapshot could add). {@link #ring} and {@link #appendOnly} keep
 * history, so every call starts its own subscription and therefore its own snapshot: a re-run fills
 * the new table with the snapshot rows instead of silently coming back empty. A subscription removes
 * itself from the registry when it closes (its table was released, or {@link #close}), so the next
 * call never gets a dead one. The subscription behind an old ring keeps running until Deephaven
 * releases that table (or {@link #close(String)} / {@link #closeAll}).
 */
public final class QuestDb {
    /** the shared (blink) subscription per key */
    private static final Map<String, QuestDbSubscription> SUBS = new ConcurrentHashMap<>();
    /** every live subscription this class started, shared or not */
    private static final Set<QuestDbSubscription> ALL = ConcurrentHashMap.newKeySet();

    private QuestDb() {
    }

    public static QuestDbSubscription subscription(String host, int port, String table, String snapshot,
            long minRefreshMillis) {
        return subscription(host, port, table, snapshot, minRefreshMillis, null);
    }

    /** @param where null or a SYMBOL-column filter, e.g. {@link #symbolFilter}{@code ("symbol", "BTC-USD")} */
    public static QuestDbSubscription subscription(String host, int port, String table, String snapshot,
            long minRefreshMillis, String where) {
        return subscription(host, port, table, snapshot, minRefreshMillis, where, false);
    }

    /**
     * @param fresh true = always start a new subscription (it replaces the registered one, which keeps
     *        running for whoever holds its table); false = share the live registered one, if any
     */
    public static QuestDbSubscription subscription(String host, int port, String table, String snapshot,
            long minRefreshMillis, String where, boolean fresh) {
        final String key = host + ":" + port + "/" + table + "/" + snapshot + "/" + where;
        if (!fresh) {
            QuestDbSubscription live = SUBS.get(key);
            if (live != null && !live.isClosed()) {
                return live;
            }
        }
        final QuestDbSubscription s;
        try {
            s = QuestDbSubscription.start(host, port, table, snapshot, minRefreshMillis, where);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException(e);
        }
        ALL.add(s);
        s.onClose(() -> {
            ALL.remove(s);
            SUBS.remove(key, s);
        });
        if (!fresh) {
            SUBS.put(key, s);
        }
        if (s.isClosed()) {
            ALL.remove(s);
            SUBS.remove(key, s);
        }
        return s;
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
        return RingTableTools.of(subscription(host, port, table, snapshot, 0, where, true).table(), capacity);
    }

    public static Table appendOnly(String host, int port, String table, String snapshot, String where) {
        return BlinkTableTools.blinkToAppendOnly(subscription(host, port, table, snapshot, 0, where, true).table());
    }

    /** {@code "column" IN ('v1','v2',...)} with quotes escaped, for the {@code where} arguments */
    public static String symbolFilter(String column, String... values) {
        StringBuilder sb = new StringBuilder("\"").append(column.replace("\"", "\"\"")).append("\" IN (");
        for (int i = 0; i < values.length; i++) {
            sb.append(i == 0 ? "" : ",").append('\'').append(values[i].replace("'", "''")).append('\'');
        }
        return sb.append(')').toString();
    }

    public static String stats() {
        StringBuilder sb = new StringBuilder();
        ALL.forEach(s -> sb.append(s).append('\n'));
        return sb.toString();
    }

    /** Closes every registered subscription of {@code table}; returns how many. */
    public static int close(String table) {
        int n = 0;
        for (QuestDbSubscription s : new ArrayList<>(ALL)) {
            if (s.tableName().equals(table)) {
                s.close();
                n++;
            }
        }
        return n;
    }

    public static void closeAll() {
        new ArrayList<>(ALL).forEach(QuestDbSubscription::close); // each removes itself
        SUBS.clear();
        ALL.clear();
    }
}
