package qdb.tier;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.ColumnType;
import io.questdb.cairo.security.AllowAllSecurityContext;
import io.questdb.cairo.sql.Record;
import io.questdb.cairo.sql.RecordCursor;
import io.questdb.cairo.sql.RecordCursorFactory;
import io.questdb.cairo.sql.RecordMetadata;
import io.questdb.griffin.SqlException;
import io.questdb.griffin.SqlExecutionContextImpl;
import io.questdb.std.str.Utf8Sequence;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Small-result SQL for the agent (system tables, partition lists). One instance per thread. */
final class Sql {
    final CairoEngine engine;
    private final SqlExecutionContextImpl ctx;

    Sql(CairoEngine engine) {
        this.engine = engine;
        this.ctx = new SqlExecutionContextImpl(engine, 1).with(AllowAllSecurityContext.INSTANCE);
    }

    SqlExecutionContextImpl ctx() {
        return ctx;
    }

    void exec(String sql) throws SqlException {
        engine.execute(sql, ctx);
    }

    List<Map<String, Object>> rows(String sql) throws SqlException {
        List<Map<String, Object>> out = new ArrayList<>();
        try (RecordCursorFactory f = engine.select(sql, ctx); RecordCursor c = f.getCursor(ctx)) {
            RecordMetadata m = f.getMetadata();
            Record r = c.getRecord();
            while (c.hasNext()) {
                Map<String, Object> row = new LinkedHashMap<>();
                for (int i = 0, n = m.getColumnCount(); i < n; i++) {
                    row.put(m.getColumnName(i), value(r, i, m.getColumnType(i)));
                }
                out.add(row);
            }
        }
        return out;
    }

    static Object value(Record r, int i, int type) {
        switch (ColumnType.tagOf(type)) {
            case ColumnType.BOOLEAN:
                return r.getBool(i);
            case ColumnType.BYTE:
                return (long) r.getByte(i);
            case ColumnType.SHORT:
                return (long) r.getShort(i);
            case ColumnType.INT: {
                int v = r.getInt(i);
                return v == Integer.MIN_VALUE ? null : (long) v;
            }
            case ColumnType.LONG: {
                long v = r.getLong(i);
                return v == Long.MIN_VALUE ? null : v;
            }
            case ColumnType.TIMESTAMP: {
                long v = r.getTimestamp(i);
                if (v == Long.MIN_VALUE) {
                    return null;
                }
                return ColumnType.isTimestampNano(type) ? v / 1000 : v; // micros
            }
            case ColumnType.DATE: {
                long v = r.getDate(i);
                return v == Long.MIN_VALUE ? null : v * 1000;
            }
            case ColumnType.DOUBLE:
                return r.getDouble(i);
            case ColumnType.FLOAT:
                return (double) r.getFloat(i);
            case ColumnType.SYMBOL: {
                CharSequence cs = r.getSymA(i);
                return cs == null ? null : cs.toString();
            }
            case ColumnType.STRING: {
                CharSequence cs = r.getStrA(i);
                return cs == null ? null : cs.toString();
            }
            case ColumnType.VARCHAR: {
                Utf8Sequence u = r.getVarcharA(i);
                return u == null ? null : u.toString();
            }
            default:
                return null;
        }
    }

    static String lit(String s) {
        return "'" + s.replace("'", "''") + "'";
    }

    static String ident(String s) {
        return "\"" + s.replace("\"", "\"\"") + "\"";
    }
}
