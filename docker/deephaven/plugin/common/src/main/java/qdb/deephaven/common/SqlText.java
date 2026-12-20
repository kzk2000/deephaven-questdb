package qdb.deephaven.common;

import java.util.List;

/** Pieces of SQL text with their quotes escaped. */
public final class SqlText {
    private SqlText() {
    }

    /** {@code 'value'} */
    public static String literal(String value) {
        return "'" + value.replace("'", "''") + "'";
    }

    /** {@code "column" IN ('v1','v2',...)} */
    public static String symbolFilter(String column, List<String> values) {
        StringBuilder sb = new StringBuilder("\"").append(column.replace("\"", "\"\"")).append("\" IN (");
        for (int i = 0; i < values.size(); i++) {
            sb.append(i == 0 ? "" : ",").append(literal(values.get(i)));
        }
        return sb.append(')').toString();
    }
}
