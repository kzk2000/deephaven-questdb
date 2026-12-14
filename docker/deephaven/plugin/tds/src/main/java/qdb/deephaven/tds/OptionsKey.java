package qdb.deephaven.tds;

import java.util.Map;

/** The options that change what a live table holds or how it behaves, as a registry-key suffix (pure JDK). */
final class OptionsKey {
    private OptionsKey() {
    }

    static String of(Map<String, Object> o) {
        return "h" + num(o, "history_seconds", 600) + ",s" + num(o, "settle_ms", 0) + ",k" + num(o, "key_horizon_seconds", 6 * 3600)
                + ",p" + bool(o, "progress", true) + ",ks" + bool(o, "key_store", true) + ",lr" + num(o, "max_late_rows", 1_000_000);
    }

    private static long num(Map<String, Object> o, String k, long def) {
        Object v = o == null ? null : o.get(k);
        return v instanceof Number n ? n.longValue() : v == null ? def : Long.parseLong(v.toString());
    }

    private static boolean bool(Map<String, Object> o, String k, boolean def) {
        Object v = o == null ? null : o.get(k);
        return v == null ? def : v instanceof Boolean b ? b : Boolean.parseBoolean(v.toString());
    }
}
