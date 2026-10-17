package qdb.pubsub;

import io.questdb.cairo.ColumnType;
import io.questdb.cairo.arr.ArrayView;
import io.questdb.cairo.sql.Record;
import io.questdb.std.BinarySequence;
import io.questdb.std.Decimal128;
import io.questdb.std.Decimal256;
import io.questdb.std.Long256;
import io.questdb.std.str.Utf8Sequence;

/**
 * 64-bit hashes of a row's dedup key and of its full value, computed straight from
 * the {@link Record} getters (no intermediate encoding, no allocation). Works the
 * same over a WAL row and a SQL row, so a value read back from the table hashes
 * identically to the WAL row that wrote it.
 */
final class RowHasher {
    private static final long NULL_MARK = 0x6A09E667F3BCC909L;
    private final Decimal128 d128 = new Decimal128();
    private final Decimal256 d256 = new Decimal256();
    long keyHash;
    long valueHash;
    long ts;

    static long fmix(long h) {
        h ^= h >>> 33;
        h *= 0xFF51AFD7ED558CCDL;
        h ^= h >>> 33;
        h *= 0xC4CEB9FE1A85EC53L;
        h ^= h >>> 33;
        return h;
    }

    private static long mix(long h, long v) {
        h ^= fmix(v + 0x9E3779B97F4A7C15L);
        return Long.rotateLeft(h, 27) * 5 + 0x52DCE729;
    }

    private static long hashChars(long h, CharSequence cs) {
        if (cs == null) {
            return mix(h, NULL_MARK);
        }
        int n = cs.length();
        h = mix(h, n);
        int i = 0;
        for (; i + 4 <= n; i += 4) {
            h = mix(h, ((long) cs.charAt(i) << 48) | ((long) cs.charAt(i + 1) << 32) | ((long) cs.charAt(i + 2) << 16) | cs.charAt(i + 3));
        }
        for (; i < n; i++) {
            h = mix(h, cs.charAt(i));
        }
        return h;
    }

    /** @param r a record in published-schema column order */
    void hash(Record r, TableSchema s) {
        long kh = 0x2545F4914F6CDD1DL;
        long vh = 0x3C6EF372FE94F82BL;
        final int[] types = s.types;
        final boolean[] isKey = s.isKey;
        for (int i = 0; i < types.length; i++) {
            long ch = hashColumn(r, i, types[i], 0x1F83D9ABFB41BD6BL * (i + 1));
            vh = mix(vh, ch);
            if (isKey[i]) {
                kh = mix(kh, ch);
            }
        }
        keyHash = kh == 0 ? 1 : kh;   // 0 is the index's empty marker
        valueHash = vh == 0 ? 1 : vh;
        ts = r.getTimestamp(s.tsIndex);
    }

    private long hashColumn(Record r, int c, int type, long h) {
        switch (ColumnType.tagOf(type)) {
            case ColumnType.BOOLEAN:
                return mix(h, r.getBool(c) ? 1 : 0);
            case ColumnType.BYTE:
                return mix(h, r.getByte(c));
            case ColumnType.SHORT:
                return mix(h, r.getShort(c));
            case ColumnType.CHAR:
                return mix(h, r.getChar(c));
            case ColumnType.INT:
                return mix(h, r.getInt(c));
            case ColumnType.IPv4:
                return mix(h, r.getIPv4(c));
            case ColumnType.LONG:
                return mix(h, r.getLong(c));
            case ColumnType.DATE:
                return mix(h, r.getDate(c));
            case ColumnType.TIMESTAMP:
                return mix(h, r.getTimestamp(c));
            case ColumnType.FLOAT: {
                float f = r.getFloat(c);
                return mix(h, Float.isNaN(f) ? NULL_MARK : Float.floatToRawIntBits(f));
            }
            case ColumnType.DOUBLE: {
                double d = r.getDouble(c);
                return mix(h, Double.isNaN(d) ? NULL_MARK : Double.doubleToRawLongBits(d));
            }
            case ColumnType.GEOBYTE:
                return mix(h, r.getGeoByte(c));
            case ColumnType.GEOSHORT:
                return mix(h, r.getGeoShort(c));
            case ColumnType.GEOINT:
                return mix(h, r.getGeoInt(c));
            case ColumnType.GEOLONG:
                return mix(h, r.getGeoLong(c));
            case ColumnType.UUID:
                return mix(mix(h, r.getLong128Lo(c)), r.getLong128Hi(c));
            case ColumnType.LONG256: {
                Long256 l = r.getLong256A(c);
                if (l == null) {
                    return mix(h, NULL_MARK);
                }
                return mix(mix(mix(mix(h, l.getLong0()), l.getLong1()), l.getLong2()), l.getLong3());
            }
            case ColumnType.SYMBOL:
                return hashChars(h, r.getSymA(c));
            case ColumnType.STRING:
                return hashChars(h, r.getStrA(c));
            case ColumnType.VARCHAR: {
                Utf8Sequence v = r.getVarcharA(c);
                if (v == null) {
                    return mix(h, NULL_MARK);
                }
                int n = v.size();
                h = mix(h, n);
                int i = 0;
                for (; i + 8 <= n; i += 8) {
                    h = mix(h, v.longAt(i));
                }
                for (; i < n; i++) {
                    h = mix(h, v.byteAt(i));
                }
                return h;
            }
            case ColumnType.BINARY: {
                BinarySequence b = r.getBin(c);
                if (b == null) {
                    return mix(h, NULL_MARK);
                }
                long n = b.length();
                h = mix(h, n);
                for (long i = 0; i < n; i++) {
                    h = mix(h, b.byteAt(i));
                }
                return h;
            }
            case ColumnType.DECIMAL64:
                return mix(h, r.getDecimal64(c));
            case ColumnType.DECIMAL128:
                r.getDecimal128(c, d128);
                return mix(mix(h, d128.getHigh()), d128.getLow());
            case ColumnType.DECIMAL256:
                r.getDecimal256(c, d256);
                return mix(mix(mix(mix(h, d256.getHh()), d256.getHl()), d256.getLh()), d256.getLl());
            case ColumnType.ARRAY: {
                ArrayView av = r.getArray(c, type);
                if (av == null || av.isNull()) {
                    return mix(h, NULL_MARK);
                }
                int dims = av.getDimCount();
                h = mix(h, dims);
                for (int d = 0; d < dims; d++) {
                    h = mix(h, av.getDimLen(d));
                }
                int card = av.getCardinality();
                if (ColumnType.decodeArrayElementType(type) == ColumnType.DOUBLE) {
                    for (int i = 0; i < card; i++) {
                        h = mix(h, Double.doubleToRawLongBits(av.getDouble(i)));
                    }
                } else {
                    for (int i = 0; i < card; i++) {
                        h = mix(h, av.getLong(i));
                    }
                }
                return h;
            }
            default:
                throw new IllegalStateException("cannot hash column type " + ColumnType.nameOf(type));
        }
    }
}
