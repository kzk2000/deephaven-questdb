package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableReader;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.wal.WalEventCursor;
import io.questdb.std.Misc;

/** Symbol values of one WAL transaction: keys below its clean count come from the table's
 * dictionary (stable once assigned), the rest from the transaction's own diff. */
final class TxnSymbols implements MappedRecord.SymbolOverlay, AutoCloseable {
    private final CairoEngine engine;
    private final TableToken token;
    private TableSchema schema;
    private TableReader symReader;
    private final java.util.HashMap<Integer, Integer> cleanByWalCol = new java.util.HashMap<>();
    private final java.util.HashMap<Integer, java.util.HashMap<Integer, String>> diffByWalCol = new java.util.HashMap<>();
    private int[] walMapOfSchema;
    private boolean[] isSym;
    private int[] readerCol;

    TxnSymbols(CairoEngine engine, TableToken token) {
        this.engine = engine;
        this.token = token;
    }

    void load(WalEventCursor.DataInfo di) {
        cleanByWalCol.clear();
        diffByWalCol.clear();
        io.questdb.cairo.wal.SymbolMapDiff d = di.nextSymbolMapDiff();
        while (d != null) {
            int col = d.getColumnIndex();
            cleanByWalCol.put(col, d.getCleanSymbolCount());
            java.util.HashMap<Integer, String> m = new java.util.HashMap<>();
            io.questdb.cairo.wal.SymbolMapDiffEntry e = d.nextEntry();
            while (e != null) {
                m.put(e.getKey(), e.getSymbol().toString());
                e = d.nextEntry();
            }
            diffByWalCol.put(col, m);
            d = di.nextSymbolMapDiff();
        }
    }

    void bind(TableSchema schema, int[] walMapOfSchema) {
        this.schema = schema;
        this.walMapOfSchema = walMapOfSchema;
        if (isSym == null) {
            isSym = new boolean[schema.columnCount()];
            readerCol = new int[schema.columnCount()];
            for (int i = 0; i < isSym.length; i++) {
                isSym[i] = io.questdb.cairo.ColumnType.tagOf(schema.types[i]) == io.questdb.cairo.ColumnType.SYMBOL;
                readerCol[i] = -1;
            }
        }
    }

    @Override
    public boolean isSymbol(int col) {
        return isSym[col];
    }

    @Override
    public CharSequence value(int col, int key) {
        final int walCol = walMapOfSchema[col];
        final Integer clean = cleanByWalCol.get(walCol);
        if (clean != null && key >= clean) {
            String v = diffByWalCol.get(walCol).get(key);
            if (v != null) {
                return v;
            }
        }
        return tableSymbol(col, key);
    }

    private CharSequence tableSymbol(int col, int key) {
        if (symReader == null) {
            symReader = engine.getReader(token);
        }
        int rc = readerCol[col];
        if (rc < 0) {
            rc = readerCol[col] = symReader.getMetadata().getColumnIndexQuiet(schema.names[col]);
        }
        io.questdb.cairo.SymbolMapReader smr = symReader.getSymbolMapReader(rc);
        if (key >= smr.getSymbolCount()) {
            symReader.reload(); // committed after the reader was opened
            smr = symReader.getSymbolMapReader(rc);
        }
        return smr.valueOf(key);
    }

    /** never keep a TableReader pinned between polls (see {@link TableHub#poll}) */
    void release() {
        Misc.free(symReader);
        symReader = null;
    }

    /** the table's schema changed: forget the cached column layout too */
    void reset() {
        release();
        isSym = null;
    }

    @Override
    public void close() {
        release();
    }
}
