package qdb.deephaven.tds;

import io.deephaven.chunk.WritableChunk;
import io.deephaven.chunk.attributes.Values;

import java.util.ArrayList;
import java.util.List;

/**
 * A {@link RowBatch} over Deephaven chunks (one per column) + per-row designated timestamp (ns), op and WAL
 * txn. Immutable once handed to the index; {@link #slice} is a view (shared arrays, {@code base} offset).
 */
final class ChunkBatch implements RowBatch {
    final Layout layout;
    final WritableChunk<Values>[] chunks;
    final long[] ts, seq;
    final byte[] op;
    final int base, n;

    ChunkBatch(Layout layout, WritableChunk<Values>[] chunks, long[] ts, byte[] op, long[] seq, int base, int n) {
        this.layout = layout;
        this.chunks = chunks;
        this.ts = ts;
        this.op = op;
        this.seq = seq;
        this.base = base;
        this.n = n;
    }

    @Override
    public int size() {
        return n;
    }

    @Override
    public long ts(int i) {
        return ts[base + i];
    }

    @Override
    public int op(int i) {
        return op[base + i];
    }

    @Override
    public long seq(int i) {
        return seq[base + i];
    }

    @Override
    public Object key(int i) {
        int[] kc = layout.keyCols;
        List<Object> k = new ArrayList<>(kc.length);
        for (int c : kc) {
            k.add(Cells.box(chunks[c], base + i));
        }
        return k;
    }

    @Override
    public long keyHash(int i) {
        return layout.keyHash(chunks, base + i);
    }

    @Override
    public RowBatch slice(int off, int len) {
        return new ChunkBatch(layout, chunks, ts, op, seq, base + off, len);
    }

    @Override
    public RowBatch select(int[] idx, int len) {
        WritableChunk<Values>[] out = layout.newChunks(len);
        long[] t = new long[len], s = new long[len];
        byte[] o = new byte[len];
        for (int k = 0; k < len; k++) {
            int r = base + idx[k];
            t[k] = ts[r];
            s[k] = seq[r];
            o[k] = op[r];
        }
        for (int c = 0; c < out.length; c++) {
            int k = 0;
            while (k < len) { // runs of consecutive source rows copy at once
                int j = k + 1;
                while (j < len && idx[j] == idx[j - 1] + 1) {
                    j++;
                }
                out[c].copyFromChunk(chunks[c], base + idx[k], k, j - k);
                k = j;
            }
        }
        return new ChunkBatch(layout, out, t, o, s, 0, len);
    }

    @Override
    public RowBatch concat(List<RowBatch> parts) {
        int total = 0;
        for (RowBatch p : parts) {
            total += p.size();
        }
        WritableChunk<Values>[] out = layout.newChunks(total);
        long[] t = new long[total], s = new long[total];
        byte[] o = new byte[total];
        int pos = 0;
        for (RowBatch p : parts) {
            ChunkBatch b = (ChunkBatch) p;
            System.arraycopy(b.ts, b.base, t, pos, b.n);
            System.arraycopy(b.seq, b.base, s, pos, b.n);
            System.arraycopy(b.op, b.base, o, pos, b.n);
            for (int c = 0; c < out.length; c++) {
                out[c].copyFromChunk(b.chunks[c], b.base, pos, b.n);
            }
            pos += b.n;
        }
        return new ChunkBatch(layout, out, t, o, s, 0, total);
    }
}
