package qdb.deephaven.common;

import io.deephaven.chunk.WritableByteChunk;
import io.deephaven.chunk.WritableCharChunk;
import io.deephaven.chunk.WritableChunk;
import io.deephaven.chunk.WritableDoubleChunk;
import io.deephaven.chunk.WritableFloatChunk;
import io.deephaven.chunk.WritableIntChunk;
import io.deephaven.chunk.WritableLongChunk;
import io.deephaven.chunk.WritableObjectChunk;
import io.deephaven.chunk.WritableShortChunk;
import io.deephaven.chunk.attributes.Values;
import io.deephaven.engine.table.ColumnDefinition;
import io.deephaven.engine.table.TableDefinition;
import io.deephaven.qst.type.Type;
import io.deephaven.util.BooleanUtils;
import io.deephaven.util.QueryConstants;
import io.questdb.client.cutlass.qwp.client.ColumnView;
import io.questdb.client.cutlass.qwp.client.QwpColumnBatch;
import io.questdb.client.cutlass.qwp.protocol.QwpConstants;
import io.questdb.client.std.Unsafe;

import java.time.Instant;
import java.util.ArrayList;
import java.util.List;

/**
 * QWP wire columns -> Deephaven columns. One {@link Col} per column decides the Deephaven type
 * and copies a batch's values straight into the stream chunk (Instant as epoch nanos, Boolean
 * as byte, per {@code StreamChunkUtils}); no Arrow, no Python, no intermediate objects for
 * numeric columns.
 */
public final class QwpColumns {
    private QwpColumns() {
    }

    public abstract static class Col {
        public final String name;
        public final byte wireType;

        public Col(String name, byte wireType) {
            this.name = name;
            this.wireType = wireType;
        }

        public abstract ColumnDefinition<?> definition();

        /** append rows [lo, hi) of column c of the batch to the chunk (positions out..) */
        public abstract void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> chunk, int out);

        /** a hash of the value at (c, row), for de-duplicating re-sent rows */
        public abstract long hash(QwpColumnBatch b, int c, int row);
    }

    /** result of {@link #map} when a column of ours is missing or retyped */
    public static final int[] INCOMPATIBLE = new int[0];

    public static TableDefinition definition(List<Col> cols) {
        List<ColumnDefinition<?>> defs = new ArrayList<>(cols.size());
        for (Col col : cols) {
            defs.add(col.definition());
        }
        return TableDefinition.of(defs);
    }

    public static List<Col> of(QwpColumnBatch b) {
        List<Col> cols = new ArrayList<>(b.getColumnCount());
        for (int c = 0; c < b.getColumnCount(); c++) {
            cols.add(of(b.getColumnName(c), b.getColumnWireType(c)));
        }
        return cols;
    }

    /**
     * For each column of {@code ours}, the index of the column of {@code theirs} with the same name and
     * wire type; null when the layouts are identical, {@link #INCOMPATIBLE} when one of ours is missing
     * or retyped.
     */
    public static int[] map(List<Col> ours, List<Col> theirs) {
        if (sameShape(ours, theirs)) {
            return null;
        }
        int[] m = new int[ours.size()];
        for (int i = 0; i < m.length; i++) {
            m[i] = -1;
            for (int j = 0; j < theirs.size(); j++) {
                if (theirs.get(j).name.equals(ours.get(i).name) && theirs.get(j).wireType == ours.get(i).wireType) {
                    m[i] = j;
                    break;
                }
            }
            if (m[i] < 0) {
                return INCOMPATIBLE;
            }
        }
        return m;
    }

    public static boolean sameShape(List<Col> a, List<Col> b) {
        if (a.size() != b.size()) {
            return false;
        }
        for (int i = 0; i < a.size(); i++) {
            if (!a.get(i).name.equals(b.get(i).name) || a.get(i).wireType != b.get(i).wireType) {
                return false;
            }
        }
        return true;
    }

    public static Col of(String name, byte t) {
        switch (t) {
            case QwpConstants.TYPE_BOOLEAN:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofBoolean(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableByteChunk<Values> k = ch.asWritableByteChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? BooleanUtils.NULL_BOOLEAN_AS_BYTE
                                    : BooleanUtils.booleanAsByte(b.getBoolValue(c, r)));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? 2 : (b.getBoolValue(c, r) ? 1 : 0);
                    }
                };
            case QwpConstants.TYPE_BYTE:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofByte(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableByteChunk<Values> k = ch.asWritableByteChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_BYTE : b.getByteValue(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getByteValue(c, r);
                    }
                };
            case QwpConstants.TYPE_SHORT:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofShort(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableShortChunk<Values> k = ch.asWritableShortChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_SHORT : b.getShortValue(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getShortValue(c, r);
                    }
                };
            case QwpConstants.TYPE_CHAR:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofChar(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableCharChunk<Values> k = ch.asWritableCharChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_CHAR : b.getCharValue(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getCharValue(c, r);
                    }
                };
            case QwpConstants.TYPE_INT:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofInt(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableIntChunk<Values> k = ch.asWritableIntChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_INT : b.getIntValue(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getIntValue(c, r);
                    }
                };
            case QwpConstants.TYPE_LONG:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofLong(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableLongChunk<Values> k = ch.asWritableLongChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_LONG : b.getLongValue(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getLongValue(c, r);
                    }
                };
            case QwpConstants.TYPE_FLOAT:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofFloat(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableFloatChunk<Values> k = ch.asWritableFloatChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_FLOAT : b.getFloatValue(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : Float.floatToRawIntBits(b.getFloatValue(c, r));
                    }
                };
            case QwpConstants.TYPE_DOUBLE:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofDouble(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableDoubleChunk<Values> k = ch.asWritableDoubleChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_DOUBLE : b.getDoubleValue(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : Double.doubleToRawLongBits(b.getDoubleValue(c, r));
                    }
                };
            case QwpConstants.TYPE_TIMESTAMP:
            case QwpConstants.TYPE_TIMESTAMP_NANOS:
            case QwpConstants.TYPE_DATE: {
                final long toNanos = t == QwpConstants.TYPE_TIMESTAMP ? 1_000L : t == QwpConstants.TYPE_DATE ? 1_000_000L : 1L;
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.of(name, Type.instantType());
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableLongChunk<Values> k = ch.asWritableLongChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? QueryConstants.NULL_LONG : b.getLongValue(c, r) * toNanos);
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getLongValue(c, r);
                    }
                };
            }
            case QwpConstants.TYPE_DOUBLE_ARRAY:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        // dimensionality is only known per row; Object holds double[] or double[][]
                        return ColumnDefinition.fromGenericType(name, Object.class);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableObjectChunk<Object, Values> k = ch.asWritableObjectChunk();
                        ColumnView v = b.column(c);
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? null : doubleArray(v.arrayRowAddr(r)));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        if (b.isNull(c, r)) {
                            return Long.MIN_VALUE;
                        }
                        double[] d = b.getDoubleArrayElements(c, r);
                        long h = d.length;
                        for (double x : d) {
                            h = h * 31 + Double.doubleToRawLongBits(x);
                        }
                        return h;
                    }
                };
            case QwpConstants.TYPE_SYMBOL:
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofString(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableObjectChunk<String, Values> k = ch.asWritableObjectChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? null : b.getSymbol(c, r)); // dictionary strings, shared
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getSymbol(c, r).hashCode();
                    }
                };
            default:
                // VARCHAR, UUID, IPv4, LONG256, GEOHASH, BINARY, DECIMAL...: as text
                return new Col(name, t) {
                    public ColumnDefinition<?> definition() {
                        return ColumnDefinition.ofString(name);
                    }

                    public void fill(QwpColumnBatch b, int c, int lo, int hi, WritableChunk<Values> ch, int out) {
                        WritableObjectChunk<String, Values> k = ch.asWritableObjectChunk();
                        for (int r = lo; r < hi; r++, out++) {
                            k.set(out, b.isNull(c, r) ? null : b.getString(c, r));
                        }
                    }

                    public long hash(QwpColumnBatch b, int c, int r) {
                        return b.isNull(c, r) ? Long.MIN_VALUE : b.getString(c, r).hashCode();
                    }
                };
        }
    }

    /** [nDims u8][dim i32 x nDims][float64 row-major] -> double[][] (2-D), else double[] (any other
     *  dimensionality, flattened row-major) */
    public static Object doubleArray(long addr) {
        final sun.misc.Unsafe u = Unsafe.getUnsafe();
        final int nDims = u.getByte(addr) & 0xFF;
        long p = addr + 1 + 4L * nDims;
        if (nDims == 2) {
            final int rows = u.getInt(addr + 1);
            final int cols = u.getInt(addr + 5);
            final double[][] out = new double[rows][cols];
            for (int i = 0; i < rows; i++) {
                for (int j = 0; j < cols; j++, p += 8) {
                    out[i][j] = u.getDouble(p);
                }
            }
            return out;
        }
        int n = 1;
        for (int d = 0; d < nDims; d++) {
            n *= u.getInt(addr + 1 + 4L * d);
        }
        final double[] out = new double[n];
        for (int i = 0; i < n; i++, p += 8) {
            out[i] = u.getDouble(p);
        }
        return out;
    }

    public static boolean isInstant(Col c) {
        return c.definition().getDataType() == Instant.class;
    }
}
