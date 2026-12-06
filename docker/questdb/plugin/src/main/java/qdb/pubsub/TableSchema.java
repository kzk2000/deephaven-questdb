package qdb.pubsub;

import io.questdb.cairo.ColumnType;
import io.questdb.cairo.sql.RecordMetadata;
import io.questdb.cutlass.qwp.codec.QwpColumnTypeMapper;
import io.questdb.cutlass.qwp.codec.QwpEgressColumnDef;
import io.questdb.std.ObjList;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/**
 * Published column set: every table column QWP egress can carry, in table order,
 * followed by two stream columns: {@code qdb_op} (BYTE) and {@code qdb_seq_txn} (LONG).
 */
final class TableSchema {
    static final String OP_COLUMN = "qdb_op";
    static final String SEQ_COLUMN = "qdb_seq_txn";

    final String[] names;
    final int[] types;
    final boolean[] isKey;
    final int tsIndex;           // schema index of the designated timestamp
    final boolean hasDedup;
    final int[] keyIndexes;      // schema indexes of dedup key columns (incl. designated ts)
    final boolean nanos;

    private TableSchema(String[] names, int[] types, boolean[] isKey, int tsIndex) {
        this.names = names;
        this.types = types;
        this.isKey = isKey;
        this.tsIndex = tsIndex;
        int nk = 0;
        for (boolean k : isKey) {
            if (k) {
                nk++;
            }
        }
        keyIndexes = new int[nk];
        for (int i = 0, k = 0; i < isKey.length; i++) {
            if (isKey[i]) {
                keyIndexes[k++] = i;
            }
        }
        hasDedup = nk > 0;
        nanos = ColumnType.isTimestampNano(types[tsIndex]);
    }

    static boolean isPublishable(int type) {
        short tag = ColumnType.tagOf(type);
        if (tag == ColumnType.DECIMAL8 || tag == ColumnType.DECIMAL16 || tag == ColumnType.DECIMAL32) {
            return false; // QWP egress has no wire type for these
        }
        try {
            QwpColumnTypeMapper.toWireType(type);
            return true;
        } catch (UnsupportedOperationException e) {
            return false;
        }
    }

    /**
     * @throws IllegalStateException if the table cannot be published faithfully
     */
    static TableSchema of(RecordMetadata m) {
        int tsCol = m.getTimestampIndex();
        if (tsCol < 0) {
            throw new IllegalStateException("table has no designated timestamp");
        }
        List<String> names = new ArrayList<>();
        List<Integer> types = new ArrayList<>();
        List<Boolean> keys = new ArrayList<>();
        int tsIndex = -1;
        for (int i = 0, n = m.getColumnCount(); i < n; i++) {
            int type = m.getColumnType(i);
            if (type < 0) {
                continue; // dropped column
            }
            boolean key = m.isDedupKey(i);
            if (!isPublishable(type)) {
                if (key) {
                    throw new IllegalStateException("dedup key column '" + m.getColumnName(i)
                            + "' has a type QWP cannot carry: " + ColumnType.nameOf(type));
                }
                continue;
            }
            if (i == tsCol) {
                tsIndex = names.size();
            }
            names.add(m.getColumnName(i));
            types.add(type);
            keys.add(key);
        }
        int[] ty = new int[types.size()];
        boolean[] k = new boolean[keys.size()];
        for (int i = 0; i < ty.length; i++) {
            ty[i] = types.get(i);
            k[i] = keys.get(i);
        }
        return new TableSchema(names.toArray(new String[0]), ty, k, tsIndex);
    }

    int columnCount() {
        return names.length;
    }

    boolean sameAs(TableSchema o) {
        return o != null && Arrays.equals(names, o.names) && Arrays.equals(types, o.types) && Arrays.equals(isKey, o.isKey);
    }

    /** QWP column defs for the published stream (table columns + op + seq). */
    ObjList<QwpEgressColumnDef> columnDefs() {
        ObjList<QwpEgressColumnDef> defs = new ObjList<>();
        for (int i = 0; i < names.length; i++) {
            QwpEgressColumnDef d = new QwpEgressColumnDef();
            d.of(names[i], types[i]);
            defs.add(d);
        }
        QwpEgressColumnDef op = new QwpEgressColumnDef();
        op.of(OP_COLUMN, ColumnType.BYTE);
        defs.add(op);
        QwpEgressColumnDef seq = new QwpEgressColumnDef();
        seq.of(SEQ_COLUMN, ColumnType.LONG);
        defs.add(seq);
        return defs;
    }

    /** {@code "a","b",...} for SELECT lists */
    String selectList() {
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < names.length; i++) {
            if (i > 0) {
                sb.append(',');
            }
            sb.append('"').append(names[i].replace("\"", "\"\"")).append('"');
        }
        return sb.toString();
    }

    /** column index by name (case-insensitive), -1 if absent */
    int indexOf(String name) {
        for (int i = 0; i < names.length; i++) {
            if (names[i].equalsIgnoreCase(name)) {
                return i;
            }
        }
        return -1;
    }

    int type(int i) {
        return types[i];
    }

    String tsColumn() {
        return '"' + names[tsIndex].replace("\"", "\"\"") + '"';
    }
}
