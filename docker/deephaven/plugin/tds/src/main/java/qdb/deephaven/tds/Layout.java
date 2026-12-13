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
        this.order = (a, i, b, j) -> {
            ChunkBatch x = (ChunkBatch) a, y = (ChunkBatch) b;
            for (int c : ord) {
                int r = Cells.compare(x.chunks[c], x.base + i, y.chunks[c], y.base + j);
                if (r != 0) {
                    return r;
                }
            }
            return 0;
        };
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
