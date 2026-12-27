package qdb.deephaven.tds;

import io.deephaven.chunk.ChunkType;
import io.deephaven.chunk.WritableChunk;
import io.deephaven.chunk.attributes.Values;
import io.deephaven.engine.table.ColumnDefinition;
import io.deephaven.engine.table.TableDefinition;
import qdb.deephaven.common.QwpColumns;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * Columns of the table: QWP column converters (from {@code common}), the Deephaven definition (arrays typed
 * {@code double[][]} from {@code table_columns()}), the key columns, and the total row order.
 */
final class Layout {
    final List<QwpColumns.Col> cols;
    final TableDefinition definition;
    final int tsCol;
    final int[] keyCols;
    /** columns hashed for the {@link KeyStore}: the DEDUP upsert keys, else every scalar column */
    final int[] hashCols;
    final boolean hasUpsertKeys;
    final Map<String, Integer> index = new HashMap<>();
    final RowOrder order;
    final String[] names;

    Layout(List<QwpColumns.Col> cols, TdsSchema schema) {
        this.cols = cols;
        this.names = new String[cols.size()];
        List<ColumnDefinition<?>> defs = new ArrayList<>();
        for (int i = 0; i < cols.size(); i++) {
            QwpColumns.Col c = cols.get(i);
            names[i] = c.name;
            index.put(c.name, i);
            int dims = schema.arrayDims.getOrDefault(c.name, 0);
            if (dims == 2) {
                defs.add(ColumnDefinition.fromGenericType(c.name, double[][].class));
            } else if (dims > 0) {
                defs.add(ColumnDefinition.fromGenericType(c.name, double[].class));
            } else {
                defs.add(c.definition());
            }
        }
        this.definition = TableDefinition.of(defs);
        this.tsCol = index.get(schema.tsColumn);
        List<String> orderNames = TotalOrder.orderBy(List.of(names), schema.upsertKeys, schema.tsColumn,
                schema.arrayDims.keySet());
        int[] ord = orderNames.stream().mapToInt(index::get).toArray();
        // key identity: DEDUP keys when the table has them, otherwise every column
        List<String> keys = schema.upsertKeys.isEmpty() ? List.of(names) : schema.upsertKeys;
        this.keyCols = keys.stream().mapToInt(index::get).toArray();
        this.hasUpsertKeys = !schema.upsertKeys.isEmpty();
        List<String> hashed = new ArrayList<>();
        for (String n : names) {
            if (hasUpsertKeys ? schema.upsertKeys.contains(n) : !schema.arrayDims.containsKey(n)) {
                hashed.add(n);
            }
        }
        this.hashCols = hashed.stream().mapToInt(index::get).toArray();
        this.order = (a, i, b, j) -> {
            ChunkBatch x = (ChunkBatch) a, y = (ChunkBatch) b;
            for (int c : ord) {
                if (x.chunks[c] == null || y.chunks[c] == null) { // every column before c is equal
                    throw new MissingColumnsException(true);
                }
                int r = Cells.compare(x.chunks[c], x.base + i, y.chunks[c], y.base + j);
                if (r != 0) {
                    return r;
                }
            }
            return 0;
        };
    }

    /**
     * 64-bit key hash of row {@code r}: {@code chunks} is indexed by layout column and only {@link #hashCols} are
     * read (the history key load fills just those). The same cells give the same hash on the stream and query
     * paths (both decode through the same {@code QwpColumns} converters).
     */
    long keyHash(WritableChunk<Values>[] chunks, int r) {
        long h = 0x9E3779B97F4A7C15L;
        for (int c : hashCols) {
            h = (h ^ Cells.hash64(chunks[c], r)) * 0xFF51AFD7ED558CCDL;
            h ^= h >>> 29;
        }
        return h;
    }

    /** chunks of {@code n} rows for the {@link #hashCols} only (others null), indexed by layout column */
    WritableChunk<Values>[] newKeyChunks(int n) {
        return newChunks(n, hashCols);
    }

    /** chunks of {@code n} rows for {@code some} columns only (others null), indexed by layout column */
    @SuppressWarnings("unchecked")
    WritableChunk<Values>[] newChunks(int n, int[] some) {
        List<ColumnDefinition<?>> defs = new ArrayList<>();
        for (int c : some) {
            defs.add(definition.getColumns().get(c));
        }
        WritableChunk<Values>[] sub = io.deephaven.stream.StreamChunkUtils.makeChunksForDefinition(TableDefinition.of(defs), n);
        WritableChunk<Values>[] out = new WritableChunk[names.length];
        for (int k = 0; k < some.length; k++) {
            sub[k].setSize(n);
            out[some[k]] = sub[k];
        }
        return out;
    }

    WritableChunk<Values>[] newChunks(int n) {
        WritableChunk<Values>[] ch = io.deephaven.stream.StreamChunkUtils.makeChunksForDefinition(definition, n);
        for (WritableChunk<Values> c : ch) {
            c.setSize(n);
        }
        return ch;
    }

    ChunkType chunkType(int c) {
        return newChunks(1)[c].getChunkType();
    }
}
