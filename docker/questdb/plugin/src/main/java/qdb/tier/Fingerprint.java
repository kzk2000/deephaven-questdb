package qdb.tier;

import qdb.util.Json;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.ColumnType;
import io.questdb.cairo.TableReader;
import io.questdb.cairo.TableReaderMetadata;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.sql.StaticSymbolTable;
import io.questdb.cairo.sql.SymbolTable;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * What must agree between the node that uploaded a Parquet partition and a node that serves it:
 * the column layout (Parquet columns map to table columns by writer index) and, for SYMBOL
 * columns, the symbol table up to the keys the file uses (Parquet partitions store symbol keys,
 * which each node resolves through its own symbol table).
 */
final class Fingerprint {
    private Fingerprint() {
    }

    /** [writer index, name, type] of every live column */
    static List<Object> schema(CairoEngine engine, TableToken tok) {
        List<Object> out = new ArrayList<>();
        try (TableReader r = engine.getReader(tok)) {
            TableReaderMetadata m = r.getMetadata();
            for (int i = 0, n = m.getColumnCount(); i < n; i++) {
                if (m.getColumnType(i) > 0) {
                    out.add(List.of((long) m.getWriterIndex(i), m.getColumnName(i).toString(), (long) m.getColumnType(i)));
                }
            }
        }
        return out;
    }

    /**
     * null when every column the uploader had maps to the same writer index, name and type here
     * (columns added since, on either side, are fine: Parquet carries no data for them)
     */
    static String schemaMatch(CairoEngine engine, TableToken tok, Object expected) {
        if (!(expected instanceof List<?> exp)) {
            return "manifest entry has no schema";
        }
        try (TableReader r = engine.getReader(tok)) {
            TableReaderMetadata m = r.getMetadata();
            for (Object o : exp) {
                if (!(o instanceof List<?> c) || c.size() != 3) {
                    return "bad schema entry " + o;
                }
                String name = String.valueOf(c.get(1));
                int col = m.getColumnIndexQuiet(name);
                if (col < 0) {
                    continue; // dropped here: the column is not read
                }
                if (m.getWriterIndex(col) != Json.num(c.get(0), -1) || m.getColumnType(col) != Json.num(c.get(2), -1)) {
                    return "column " + name + " differs from the uploader's (writer index or type)";
                }
            }
        }
        return null;
    }

    /** per SYMBOL column: [symbol count, hash of values 0..count-1] */
    static Map<String, Object> symbols(CairoEngine engine, TableToken tok) {
        Map<String, Object> out = new LinkedHashMap<>();
        try (TableReader r = engine.getReader(tok)) {
            TableReaderMetadata m = r.getMetadata();
            for (int i = 0, n = m.getColumnCount(); i < n; i++) {
                if (ColumnType.isSymbol(m.getColumnType(i))) {
                    StaticSymbolTable st = r.getSymbolMapReader(i);
                    int count = st.getSymbolCount();
                    out.put(m.getColumnName(i).toString(), List.of((long) count, prefixHash(st, count)));
                }
            }
        }
        return out;
    }

    /** null when this node resolves every key the uploader's file can hold to the same value */
    @SuppressWarnings("unchecked")
    static String symbolsMatch(CairoEngine engine, TableToken tok, Object expected) {
        if (!(expected instanceof Map<?, ?> exp)) {
            return "manifest entry has no symbol fingerprint";
        }
        try (TableReader r = engine.getReader(tok)) {
            TableReaderMetadata m = r.getMetadata();
            for (Map.Entry<String, Object> e : ((Map<String, Object>) exp).entrySet()) {
                int col = m.getColumnIndexQuiet(e.getKey());
                if (col < 0 || !ColumnType.isSymbol(m.getColumnType(col)) || !(e.getValue() instanceof List<?> l) || l.size() != 2) {
                    return "symbol column " + e.getKey() + " missing here";
                }
                int count = (int) Json.num(l.get(0), -1);
                long hash = Json.num(l.get(1), 0);
                StaticSymbolTable st = r.getSymbolMapReader(col);
                if (st.getSymbolCount() < count || prefixHash(st, count) != hash) {
                    return "symbol table of " + e.getKey() + " differs from the uploader's";
                }
            }
        }
        return null;
    }

    private static long prefixHash(SymbolTable st, int count) {
        long h = 0x2545F4914F6CDD1DL;
        for (int k = 0; k < count; k++) {
            CharSequence v = st.valueOf(k);
            h = mix(h, v == null ? 0x5bd1e995 : v.toString().hashCode());
        }
        return h;
    }

    private static long mix(long h, long v) {
        h ^= v + 0x9E3779B97F4A7C15L + (h << 6) + (h >>> 2);
        h *= 0xFF51AFD7ED558CCDL;
        return h ^ (h >>> 33);
    }
}
