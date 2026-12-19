package qdb.pubsub;

import java.util.Locale;

/**
 * {@code SUBSCRIBE <table> [SNAPSHOT <n>(s|m|h|d) | SNAPSHOT ALL | SINCE <ticks>] [WHERE <symbol col> IN ('a', ...) | = 'a']}
 * <p>
 * Without SNAPSHOT the stream starts at the table's current applied position.
 * With SNAPSHOT it first returns the table's rows in that trailing window
 * ({@code qdb_op = 3}), then continues seamlessly with live rows.
 * SINCE takes an absolute bound in the designated timestamp's own units (micros or nanos
 * since epoch): snapshot every row with {@code ts >= ticks}, then live. This is how a client
 * that pages older history from QuestDB itself attaches the push stream at a fixed watermark.
 */
final class Subscribe {
    static final String USAGE = "this endpoint only accepts: SUBSCRIBE <table> [SNAPSHOT <n>s|m|h|d | SNAPSHOT ALL | SINCE <ticks>]"
            + " [WHERE <symbol column> IN ('a', 'b', ...)] [PROGRESS [<ms>]] or HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <width> [WHERE <symbol column> IN ('a', 'b', ...)]";
    final String table;
    /** -1 = no snapshot; Long.MAX_VALUE = all rows; else trailing seconds */
    final long snapshotSeconds;
    /** Long.MIN_VALUE = not given; else absolute lower bound in table timestamp units */
    final long sinceTicks;
    /** optional row filter: only rows whose SYMBOL column {@code filterColumn} is one of {@code filterValues} */
    String filterColumn;
    java.util.List<String> filterValues;
    /** PROGRESS option: -1 = off, 0 = on with the server's idle interval, else the idle interval in ms */
    long progressMillis = -1;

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
        // trailing option: PROGRESS [<idle ms>] (a quoted WHERE value ends in a quote, so it cannot match)
        long progress = -1;
        int[] opt = progressOption(sql);
        if (opt != null && sql.substring(0, opt[0]).trim().split("\\s+").length >= 2) {
            String ms = opt[1] < 0 ? null : sql.substring(opt[1]);
            sql = sql.substring(0, opt[0]).trim();
            progress = 0;
            if (ms != null) {
                try {
                    progress = Long.parseLong(ms);
                } catch (NumberFormatException e) {
                    throw new IllegalArgumentException(USAGE);
                }
                if (progress < 10 || progress > 3_600_000) {
                    throw new IllegalArgumentException("PROGRESS <ms> must be 10 to 3600000");
                }
            }
        }
        Subscribe s = parseBody(sql);
        s.progressMillis = progress;
        return s;
    }

    /**
     * Finds a trailing {@code PROGRESS [<digits>]} in a trimmed statement by scanning back from the end
     * (linear: a regex here backtracked quadratically on long runs of whitespace).
     * @return {start of the whitespace before PROGRESS, start of the digits or -1}, or null
     */
    private static int[] progressOption(String sql) {
        int digits = -1;
        int end = sql.length();
        int b = tokenStart(sql, end);
        if (b > 0 && b < end && isDigits(sql, b, end)) {
            digits = b;
            end = b;
            while (end > 0 && Character.isWhitespace(sql.charAt(end - 1))) {
                end--;
            }
            b = tokenStart(sql, end);
        }
        if (b <= 0 || end - b != 8 || !sql.regionMatches(true, b, "PROGRESS", 0, 8)) {
            return null;
        }
        return new int[]{b, digits};
    }

    /** start of the whitespace-delimited token that ends at {@code end} */
    private static int tokenStart(String s, int end) {
        int i = end;
        while (i > 0 && !Character.isWhitespace(s.charAt(i - 1))) {
            i--;
        }
        return i;
    }

    private static boolean isDigits(String s, int from, int to) {
        for (int i = from; i < to; i++) {
            if (s.charAt(i) < '0' || s.charAt(i) > '9') {
                return false;
            }
        }
        return true;
    }

    private static Subscribe parseBody(String sql) {
        int where = findWhere(sql);
        if (where < 0) {
            return parseHead(sql);
        }
        Subscribe s = parseHead(sql.substring(0, where).trim());
        parseFilter(sql.substring(where + 5).trim(), s);
        return s;
    }

    /**
     * The filter clause alone (the text after WHERE), parsed by the same code as SUBSCRIBE's:
     * returns a Subscribe whose only meaningful fields are filterColumn / filterValues.
     */
    static Subscribe parseFilterClause(String clause) {
        Subscribe s = new Subscribe("", -1);
        parseFilter(clause.trim(), s);
        return s;
    }

    /** index of the WHERE keyword outside quotes, or -1 */
    static int findWhere(String sql) {
        char quote = 0;
        for (int i = 0; i < sql.length(); i++) {
            char c = sql.charAt(i);
            if (quote != 0) {
                if (c == quote) {
                    quote = 0;
                }
            } else if (c == '\'' || c == '"') {
                quote = c;
            } else if ((c == 'w' || c == 'W') && sql.regionMatches(true, i, "where", 0, 5)
                    && i > 0 && Character.isWhitespace(sql.charAt(i - 1))
                    && i + 5 < sql.length() && Character.isWhitespace(sql.charAt(i + 5))) {
                return i;
            }
        }
        return -1;
    }

    /** {@code col IN ('a', 'b')} or {@code col = 'a'}; values are single-quoted, '' escapes a quote */
    private static void parseFilter(String f, Subscribe s) {
        int i = 0;
        int n = f.length();
        int st = i;
        if (i < n && f.charAt(i) == '"') {
            int e = f.indexOf('"', 1);
            if (e < 0) {
                throw new IllegalArgumentException(USAGE);
            }
            s.filterColumn = f.substring(1, e);
            i = e + 1;
        } else {
            while (i < n && (Character.isLetterOrDigit(f.charAt(i)) || f.charAt(i) == '_')) {
                i++;
            }
            s.filterColumn = f.substring(st, i);
        }
        if (s.filterColumn.isEmpty()) {
            throw new IllegalArgumentException(USAGE);
        }
        String rest = f.substring(i).trim();
        java.util.List<String> vals = new java.util.ArrayList<>();
        if (rest.startsWith("=")) {
            int[] pos = {0};
            String body = rest.substring(1).trim();
            vals.add(quoted(body, pos));
            if (pos[0] != body.length()) {
                throw new IllegalArgumentException(USAGE);
            }
        } else if (rest.regionMatches(true, 0, "IN", 0, 2)) {
            String body = rest.substring(2).trim();
            if (!body.startsWith("(") || !body.endsWith(")")) {
                throw new IllegalArgumentException(USAGE);
            }
            body = body.substring(1, body.length() - 1).trim();
            int[] pos = {0};
            while (true) {
                vals.add(quoted(body, pos));
                while (pos[0] < body.length() && Character.isWhitespace(body.charAt(pos[0]))) {
                    pos[0]++;
                }
                if (pos[0] == body.length()) {
                    break;
                }
                if (body.charAt(pos[0]) != ',') {
                    throw new IllegalArgumentException(USAGE);
                }
                pos[0]++;
                while (pos[0] < body.length() && Character.isWhitespace(body.charAt(pos[0]))) {
                    pos[0]++;
                }
            }
        } else {
            throw new IllegalArgumentException(USAGE);
        }
        if (vals.isEmpty() || vals.size() > 100_000) {
            throw new IllegalArgumentException("WHERE needs 1 to 100000 values");
        }
        s.filterValues = vals;
    }

    private static String quoted(String b, int[] pos) {
        int i = pos[0];
        if (i >= b.length() || b.charAt(i) != '\'') {
            throw new IllegalArgumentException(USAGE);
        }
        StringBuilder sb = new StringBuilder();
        i++;
        while (true) {
            if (i >= b.length()) {
                throw new IllegalArgumentException(USAGE);
            }
            char c = b.charAt(i++);
            if (c == '\'') {
                if (i < b.length() && b.charAt(i) == '\'') {
                    sb.append('\'');
                    i++;
                    continue;
                }
                break;
            }
            sb.append(c);
        }
        pos[0] = i;
        return sb.toString();
    }

    /** the same filter as a SQL predicate (for snapshots), or null */
    String filterSql() {
        if (filterColumn == null) {
            return null;
        }
        StringBuilder sb = new StringBuilder().append('"').append(filterColumn.replace("\"", "\"\"")).append("\" IN (");
        for (int i = 0; i < filterValues.size(); i++) {
            if (i > 0) {
                sb.append(',');
            }
            sb.append('\'').append(filterValues.get(i).replace("'", "''")).append('\'');
        }
        return sb.append(')').toString();
    }

    private static Subscribe parseHead(String sql) {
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
