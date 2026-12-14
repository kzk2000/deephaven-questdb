package qdb.pubsub;

import io.questdb.cairo.GeoHashes;
import io.questdb.cairo.arr.ArrayView;
import io.questdb.cairo.sql.Record;
import io.questdb.std.BinarySequence;
import io.questdb.std.Decimal128;
import io.questdb.std.Decimal256;
import io.questdb.std.Decimals;
import io.questdb.std.Long256;
import io.questdb.std.Long256Impl;
import io.questdb.std.Numbers;
import io.questdb.std.str.Utf8Sequence;

/**
 * Presents a source row (WAL row or SQL row) in published-schema order:
 * columns {@code [0, n)} map to source columns (or null when absent), column
 * {@code n} is {@code qdb_op}, column {@code n+1} is {@code qdb_seq_txn}.
 * Zero-copy: every getter delegates.
 */
final class MappedRecord implements Record {
    /**
     * The value of an absent column (a column the source row does not have, every data column of a PROGRESS
     * marker): QuestDB's SQL NULL of each type. Not {@code io.questdb.cairo.sql.NullRecord}: on 10.2.0 that
     * class overrides nothing, so every getter throws UnsupportedOperationException (the PROGRESS marker's
     * designated timestamp made the hub loop throw ~600 times a second and no marker was ever sent).
     */
    static final Record NULL = new Record() {
        @Override public ArrayView getArray(int col, int columnType) { return null; }
        @Override public BinarySequence getBin(int col) { return null; }
        @Override public long getBinLen(int col) { return -1; }
        @Override public boolean getBool(int col) { return false; }
        @Override public byte getByte(int col) { return 0; }
        @Override public char getChar(int col) { return 0; }
        @Override public long getDate(int col) { return Numbers.LONG_NULL; }
        @Override public byte getDecimal8(int col) { return Decimals.DECIMAL8_NULL; }
        @Override public short getDecimal16(int col) { return Decimals.DECIMAL16_NULL; }
        @Override public int getDecimal32(int col) { return Decimals.DECIMAL32_NULL; }
        @Override public long getDecimal64(int col) { return Decimals.DECIMAL64_NULL; }
        @Override public void getDecimal128(int col, Decimal128 sink) { sink.ofRawNull(); }
        @Override public void getDecimal256(int col, Decimal256 sink) { sink.ofRawNull(); }
        @Override public double getDouble(int col) { return Double.NaN; }
        @Override public float getFloat(int col) { return Float.NaN; }
        @Override public byte getGeoByte(int col) { return GeoHashes.BYTE_NULL; }
        @Override public short getGeoShort(int col) { return GeoHashes.SHORT_NULL; }
        @Override public int getGeoInt(int col) { return GeoHashes.INT_NULL; }
        @Override public long getGeoLong(int col) { return GeoHashes.NULL; }
        @Override public int getIPv4(int col) { return Numbers.IPv4_NULL; }
        @Override public int getInt(int col) { return Numbers.INT_NULL; }
        @Override public long getLong(int col) { return Numbers.LONG_NULL; }
        @Override public long getLong128Hi(int col) { return Numbers.LONG_NULL; }
        @Override public long getLong128Lo(int col) { return Numbers.LONG_NULL; }
        @Override public Long256 getLong256A(int col) { return Long256Impl.NULL_LONG256; }
        @Override public Long256 getLong256B(int col) { return Long256Impl.NULL_LONG256; }
        @Override public short getShort(int col) { return 0; }
        @Override public CharSequence getStrA(int col) { return null; }
        @Override public CharSequence getStrB(int col) { return null; }
        @Override public int getStrLen(int col) { return -1; }
        @Override public CharSequence getSymA(int col) { return null; }
        @Override public CharSequence getSymB(int col) { return null; }
        @Override public long getTimestamp(int col) { return Numbers.LONG_NULL; }
        @Override public Utf8Sequence getVarcharA(int col) { return null; }
        @Override public Utf8Sequence getVarcharB(int col) { return null; }
        @Override public int getVarcharSize(int col) { return -1; }
    };
    private Record base;
    private int[] map;
    private int n;
    private byte op;
    private long seq;
    private SymbolOverlay symbols; // non-null for WAL rows: per-transaction symbol keys

    /** Resolves a WAL symbol key of schema column {@code col}; null result = SQL null. */
    interface SymbolOverlay {
        boolean isSymbol(int col);

        CharSequence value(int col, int key);
    }

    MappedRecord of(Record base, int[] map, int n) {
        return of(base, map, n, null);
    }

    MappedRecord of(Record base, int[] map, int n, SymbolOverlay symbols) {
        this.base = base;
        this.map = map;
        this.n = n;
        this.symbols = symbols;
        return this;
    }

    void stream(byte op, long seq) {
        this.op = op;
        this.seq = seq;
    }

    private Record src(int col) {
        return map[col] < 0 ? NULL : base;
    }

    private int c(int col) {
        int m = map[col];
        return m < 0 ? 0 : m;
    }

    @Override
    public ArrayView getArray(int col, int columnType) {
        return src(col).getArray(c(col), columnType);
    }

    @Override
    public BinarySequence getBin(int col) {
        return src(col).getBin(c(col));
    }

    @Override
    public long getBinLen(int col) {
        return src(col).getBinLen(c(col));
    }

    @Override
    public boolean getBool(int col) {
        return src(col).getBool(c(col));
    }

    @Override
    public byte getByte(int col) {
        if (col == n) {
            return op;
        }
        return src(col).getByte(c(col));
    }

    @Override
    public char getChar(int col) {
        return src(col).getChar(c(col));
    }

    @Override
    public long getDate(int col) {
        return src(col).getDate(c(col));
    }

    @Override
    public void getDecimal128(int col, Decimal128 sink) {
        src(col).getDecimal128(c(col), sink);
    }

    @Override
    public void getDecimal256(int col, Decimal256 sink) {
        src(col).getDecimal256(c(col), sink);
    }

    @Override
    public byte getDecimal8(int col) {
        return src(col).getDecimal8(c(col));
    }

    @Override
    public short getDecimal16(int col) {
        return src(col).getDecimal16(c(col));
    }

    @Override
    public int getDecimal32(int col) {
        return src(col).getDecimal32(c(col));
    }

    @Override
    public long getDecimal64(int col) {
        return src(col).getDecimal64(c(col));
    }

    @Override
    public double getDouble(int col) {
        return src(col).getDouble(c(col));
    }

    @Override
    public float getFloat(int col) {
        return src(col).getFloat(c(col));
    }

    @Override
    public byte getGeoByte(int col) {
        return src(col).getGeoByte(c(col));
    }

    @Override
    public int getGeoInt(int col) {
        return src(col).getGeoInt(c(col));
    }

    @Override
    public long getGeoLong(int col) {
        return src(col).getGeoLong(c(col));
    }

    @Override
    public short getGeoShort(int col) {
        return src(col).getGeoShort(c(col));
    }

    @Override
    public int getIPv4(int col) {
        return src(col).getIPv4(c(col));
    }

    @Override
    public int getInt(int col) {
        return src(col).getInt(c(col));
    }

    @Override
    public long getLong(int col) {
        if (col == n + 1) {
            return seq;
        }
        return src(col).getLong(c(col));
    }

    @Override
    public long getLong128Hi(int col) {
        return src(col).getLong128Hi(c(col));
    }

    @Override
    public long getLong128Lo(int col) {
        return src(col).getLong128Lo(c(col));
    }

    @Override
    public Long256 getLong256A(int col) {
        return src(col).getLong256A(c(col));
    }

    @Override
    public Long256 getLong256B(int col) {
        return src(col).getLong256B(c(col));
    }

    @Override
    public short getShort(int col) {
        return src(col).getShort(c(col));
    }

    @Override
    public CharSequence getStrA(int col) {
        return src(col).getStrA(c(col));
    }

    @Override
    public CharSequence getStrB(int col) {
        return src(col).getStrB(c(col));
    }

    @Override
    public int getStrLen(int col) {
        return src(col).getStrLen(c(col));
    }

    @Override
    public CharSequence getSymA(int col) {
        if (symbols != null && map[col] >= 0 && symbols.isSymbol(col)) {
            // WalReader resolves keys from a segment-cumulative map, which is wrong when several
            // transactions in one segment added new symbols (WAL keys restart at the committed
            // count on every commit): resolve with this transaction's own diff instead.
            int key = base.getInt(map[col]);
            return key == io.questdb.cairo.sql.SymbolTable.VALUE_IS_NULL ? null : symbols.value(col, key);
        }
        return src(col).getSymA(c(col));
    }

    @Override
    public CharSequence getSymB(int col) {
        return getSymA(col);
    }

    @Override
    public long getTimestamp(int col) {
        return src(col).getTimestamp(c(col));
    }

    @Override
    public Utf8Sequence getVarcharA(int col) {
        return src(col).getVarcharA(c(col));
    }

    @Override
    public Utf8Sequence getVarcharB(int col) {
        return src(col).getVarcharB(c(col));
    }

    @Override
    public int getVarcharSize(int col) {
        return src(col).getVarcharSize(c(col));
    }
}
