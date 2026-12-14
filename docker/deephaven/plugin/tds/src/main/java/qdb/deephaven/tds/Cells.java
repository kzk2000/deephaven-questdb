package qdb.deephaven.tds;

import io.deephaven.chunk.WritableChunk;
import io.deephaven.chunk.attributes.Values;
import io.deephaven.util.QueryConstants;

import java.util.Arrays;

/** Per-type cell access on Deephaven chunks: compare, box (keys), set null. */
final class Cells {
    private Cells() {
    }

    /** a double[][] / double[] value with content equality, for row keys */
    record Arr(Object v) {
        @Override
        public boolean equals(Object o) {
            return o instanceof Arr a && Arrays.deepEquals(new Object[]{v}, new Object[]{a.v});
        }

        @Override
        public int hashCode() {
            return Arrays.deepHashCode(new Object[]{v});
        }
    }

    static int compare(WritableChunk<Values> a, int i, WritableChunk<Values> b, int j) {
        switch (a.getChunkType()) {
            case Byte:
                return Byte.compare(a.asByteChunk().get(i), b.asByteChunk().get(j));
            case Char:
                return Character.compare(a.asCharChunk().get(i), b.asCharChunk().get(j));
            case Short:
                return Short.compare(a.asShortChunk().get(i), b.asShortChunk().get(j));
            case Int:
                return Integer.compare(a.asIntChunk().get(i), b.asIntChunk().get(j));
            case Long:
                return Long.compare(a.asLongChunk().get(i), b.asLongChunk().get(j));
            case Float:
                return Float.compare(a.asFloatChunk().get(i), b.asFloatChunk().get(j));
            case Double:
                return Double.compare(a.asDoubleChunk().get(i), b.asDoubleChunk().get(j));
            default: {
                Object x = a.asObjectChunk().get(i), y = b.asObjectChunk().get(j);
                if (x == y) {
                    return 0;
                }
                if (x == null || y == null) {
                    return x == null ? -1 : 1;
                }
                if (x instanceof String s) {
                    return s.compareTo((String) y);
                }
                if (x instanceof double[][] p) {
                    return TotalOrder.compareBits(p, (double[][]) y);
                }
                if (x instanceof double[] p) {
                    return TotalOrder.compareBits(p, (double[]) y);
                }
                return 0;
            }
        }
    }

    private static long mix(long v) {
        v ^= v >>> 33;
        v *= 0xFF51AFD7ED558CCDL;
        v ^= v >>> 33;
        v *= 0xC4CEB9FE1A85EC53L;
        return v ^ (v >>> 33);
    }

    private static long bits(double[] a) {
        long h = 0x84222325CBF29CE4L ^ a.length;
        for (double d : a) {
            h = (h ^ Double.doubleToLongBits(d)) * 0x100000001B3L;
        }
        return mix(h);
    }

    /** 64-bit hash of a cell (strings and arrays by content, null distinct from every value of the type) */
    static long hash64(WritableChunk<Values> c, int i) {
        switch (c.getChunkType()) {
            case Byte:
                return mix(c.asByteChunk().get(i));
            case Char:
                return mix(c.asCharChunk().get(i));
            case Short:
                return mix(c.asShortChunk().get(i));
            case Int:
                return mix(c.asIntChunk().get(i));
            case Long:
                return mix(c.asLongChunk().get(i));
            case Float:
                return mix(Float.floatToIntBits(c.asFloatChunk().get(i)));
            case Double:
                return mix(Double.doubleToLongBits(c.asDoubleChunk().get(i)));
            default: {
                Object o = c.asObjectChunk().get(i);
                if (o == null) {
                    return 0x6A09E667F3BCC909L;
                }
                if (o instanceof String s) {
                    long h = 0xCBF29CE484222325L ^ s.length();
                    for (int k = 0; k < s.length(); k++) {
                        h = (h ^ s.charAt(k)) * 0x100000001B3L;
                    }
                    return mix(h);
                }
                if (o instanceof java.time.Instant t) {
                    return mix(t.getEpochSecond() * 1_000_000_000L + t.getNano());
                }
                if (o instanceof double[] a) {
                    return bits(a);
                }
                if (o instanceof double[][] a) {
                    long h = 0x3C6EF372FE94F82BL ^ a.length;
                    for (double[] row : a) {
                        h = (h ^ (row == null ? 0 : bits(row))) * 0x100000001B3L;
                    }
                    return mix(h);
                }
                return mix(o.hashCode());
            }
        }
    }

    static Object box(WritableChunk<Values> c, int i) {
        switch (c.getChunkType()) {
            case Byte:
                return c.asByteChunk().get(i);
            case Char:
                return c.asCharChunk().get(i);
            case Short:
                return c.asShortChunk().get(i);
            case Int:
                return c.asIntChunk().get(i);
            case Long:
                return c.asLongChunk().get(i);
            case Float:
                return c.asFloatChunk().get(i);
            case Double:
                return c.asDoubleChunk().get(i);
            default: {
                Object o = c.asObjectChunk().get(i);
                return o != null && o.getClass().isArray() ? new Arr(o) : o;
            }
        }
    }

    static void setNull(WritableChunk<Values> c, int i) {
        switch (c.getChunkType()) {
            case Byte:
                c.asWritableByteChunk().set(i, QueryConstants.NULL_BYTE);
                break;
            case Char:
                c.asWritableCharChunk().set(i, QueryConstants.NULL_CHAR);
                break;
            case Short:
                c.asWritableShortChunk().set(i, QueryConstants.NULL_SHORT);
                break;
            case Int:
                c.asWritableIntChunk().set(i, QueryConstants.NULL_INT);
                break;
            case Long:
                c.asWritableLongChunk().set(i, QueryConstants.NULL_LONG);
                break;
            case Float:
                c.asWritableFloatChunk().set(i, QueryConstants.NULL_FLOAT);
                break;
            case Double:
                c.asWritableDoubleChunk().set(i, QueryConstants.NULL_DOUBLE);
                break;
            default:
                c.asWritableObjectChunk().set(i, null);
        }
    }
}
