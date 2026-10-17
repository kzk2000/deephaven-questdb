package qdb.pubsub;

import java.util.Locale;

/**
 * {@code SUBSCRIBE <table> [SNAPSHOT <n>(s|m|h|d) | SNAPSHOT ALL | SINCE <ticks>]}
 * <p>
 * Without SNAPSHOT the stream starts at the table's current applied position.
 * With SNAPSHOT it first returns the table's rows in that trailing window
 * ({@code qdb_op = 3}), then continues seamlessly with live rows.
 * SINCE takes an absolute bound in the designated timestamp's own units (micros or nanos
 * since epoch): snapshot every row with {@code ts >= ticks}, then live. This is how a client
 * that pages older history from QuestDB itself attaches the push stream at a fixed watermark.
 */
final class Subscribe {
    static final String USAGE = "this endpoint only accepts: SUBSCRIBE <table> [SNAPSHOT <n>s|m|h|d | SNAPSHOT ALL | SINCE <ticks>] or HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <width>";
    final String table;
    /** -1 = no snapshot; Long.MAX_VALUE = all rows; else trailing seconds */
    final long snapshotSeconds;
    /** Long.MIN_VALUE = not given; else absolute lower bound in table timestamp units */
    final long sinceTicks;

    private Subscribe(String table, long snapshotSeconds) {
        this(table, snapshotSeconds, Long.MIN_VALUE);
    }

    private Subscribe(String table, long snapshotSeconds, long sinceTicks) {
        this.table = table;
        this.snapshotSeconds = snapshotSeconds;
        this.sinceTicks = sinceTicks;
    }

    static Subscribe parse(CharSequence sqlText) {
        String sql = sqlText.toString().trim();
        if (sql.endsWith(";")) {
            sql = sql.substring(0, sql.length() - 1).trim();
        }
        String[] t = sql.split("\\s+");
        if (t.length < 2 || !t[0].equalsIgnoreCase("SUBSCRIBE")) {
            throw new IllegalArgumentException(USAGE);
        }
        String table = unquote(t[1]);
        if (t.length == 2) {
            return new Subscribe(table, -1);
        }
        if (t.length == 4 && t[2].equalsIgnoreCase("SINCE")) {
            try {
                return new Subscribe(table, -1, Long.parseLong(t[3]));
            } catch (NumberFormatException e) {
                throw new IllegalArgumentException(USAGE);
            }
        }
        if (t.length == 4 && t[2].equalsIgnoreCase("SNAPSHOT")) {
            String d = t[3].toLowerCase(Locale.ROOT);
            if (d.equals("all")) {
                return new Subscribe(table, Long.MAX_VALUE);
            }
            if (d.length() >= 2) {
                long mult = switch (d.charAt(d.length() - 1)) {
                    case 's' -> 1;
                    case 'm' -> 60;
                    case 'h' -> 3600;
                    case 'd' -> 86400;
                    default -> -1;
                };
                if (mult > 0) {
                    try {
                        long n = Long.parseLong(d.substring(0, d.length() - 1));
                        if (n >= 0) {
                            return new Subscribe(table, n * mult);
                        }
                    } catch (NumberFormatException ignored) {
                    }
                }
            }
        }
        throw new IllegalArgumentException(USAGE);
    }

    private static String unquote(String s) {
        if (s.length() >= 2 && (s.charAt(0) == '"' || s.charAt(0) == '\'') && s.charAt(s.length() - 1) == s.charAt(0)) {
            return s.substring(1, s.length() - 1);
        }
        return s;
    }
}
