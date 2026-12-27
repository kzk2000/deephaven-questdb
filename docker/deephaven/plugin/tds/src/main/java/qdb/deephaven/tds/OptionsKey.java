package qdb.deephaven.tds;

import java.util.Map;

/**
 * Every option that changes what a live table holds or how it behaves, as a registry-key suffix (pure JDK):
 * two calls that differ in any of them get two instances. {@code symbols} and {@code symbol_column} are in
 * the key before this suffix.
 */
final class OptionsKey {
    private OptionsKey() {
    }

    static String of(Map<String, Object> o) {
        return "h" + num(o, "history_seconds", 600) + ",s" + num(o, "settle_ms", 0) + ",k" + num(o, "key_horizon_seconds", 6 * 3600)
                + ",p" + bool(o, "progress", true) + ",ks" + bool(o, "key_store", true) + ",lr" + num(o, "max_late_rows", 1_000_000)
                + ",hr" + num(o, "hot_rows", 200_000) + ",pg" + num(o, "page_size", 65536) + ",pl" + num(o, "pool", 3)
                + ",rw" + num(o, "read_wait_ms", -1) + ",pm" + num(o, "progress_ms", 100)
                + ",sn" + bool(o, "safety_net", true) + ",sc" + num(o, "settle_cap_ms", 2000)
                + ",sl" + num(o, "safety_late_rows", 100) + ",sw" + bool(o, "stream_watermark", true)
                + ",cf" + bool(o, "column_fetch", false)
                + ",pr" + num(o, "pre_max_rows", PreBuffer.DEFAULT_MAX_ROWS);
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
