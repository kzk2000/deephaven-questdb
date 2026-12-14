package qdb.deephaven.tds;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/** Array-backed RowBatch for tests and the benchmark: (ts, id, val, seq, op, book). key = whole row content. */
final class TestBatch implements RowBatch {
    final long[] ts, id, val, seq;
    final int[] op;
    final double[][][] book; // nullable per row
    final int off, len;

    TestBatch(long[] ts, long[] id, long[] val, long[] seq, int[] op, double[][][] book, int off, int len) {
        this.ts = ts;
        this.id = id;
        this.val = val;
        this.seq = seq;
        this.op = op;
        this.book = book;
        this.off = off;
        this.len = len;
    }

    record Row(long ts, long id, long val, long seq, int op, double[][] book) {
        Row(long ts, long id, long val, long seq, int op) {
            this(ts, id, val, seq, op, null);
        }
    }

    static TestBatch of(List<Row> rows) {
        int n = rows.size();
        long[] ts = new long[n], id = new long[n], val = new long[n], seq = new long[n];
        int[] op = new int[n];
        double[][][] book = new double[n][][];
        for (int i = 0; i < n; i++) {
            Row r = rows.get(i);
            ts[i] = r.ts;
            id[i] = r.id;
            val[i] = r.val;
            seq[i] = r.seq;
            op[i] = r.op;
            book[i] = r.book;
        }
        return new TestBatch(ts, id, val, seq, op, book, 0, n);
    }

    static final RowOrder SCALAR = TotalOrder.byTimestampThen(
            TotalOrder.then((a, i, b, j) -> Long.compare(((TestBatch) a).id(i), ((TestBatch) b).id(j)),
                    (a, i, b, j) -> Long.compare(((TestBatch) a).val(i), ((TestBatch) b).val(j))));
    static final RowOrder FULL = TotalOrder.then(SCALAR,
            (a, i, b, j) -> TotalOrder.compareBits(((TestBatch) a).book(i), ((TestBatch) b).book(j)));

    long id(int i) {
        return id[off + i];
    }

    long val(int i) {
        return val[off + i];
    }

    double[][] book(int i) {
        return book[off + i];
    }

    @Override public int size() { return len; }
    @Override public long ts(int i) { return ts[off + i]; }
    @Override public int op(int i) { return op[off + i]; }
    @Override public long seq(int i) { return seq[off + i]; }

    @Override
    public Object key(int i) {
        // DEDUP key (ts, id) for scalar tables; the whole row content for books (no DEDUP)
        return book(i) == null ? Arrays.asList(ts(i), id(i)) : Arrays.asList(ts(i), id(i), val(i), Arrays.deepHashCode(book(i)));
    }

    @Override
    public RowBatch slice(int o, int n) {
        return new TestBatch(ts, id, val, seq, op, book, off + o, n);
    }

    @Override
    public RowBatch select(int[] idx, int n) {
        long[] t = new long[n], d = new long[n], v = new long[n], s = new long[n];
        int[] o = new int[n];
        double[][][] b = new double[n][][];
        for (int k = 0; k < n; k++) {
            int i = off + idx[k];
            t[k] = ts[i];
            d[k] = id[i];
            v[k] = val[i];
            s[k] = seq[i];
            o[k] = op[i];
            b[k] = book[i];
        }
        return new TestBatch(t, d, v, s, o, b, 0, n);
    }

    @Override
    public RowBatch concat(List<RowBatch> parts) {
        int n = 0;
        for (RowBatch p : parts) n += p.size();
        long[] t = new long[n], d = new long[n], v = new long[n], s = new long[n];
        int[] o = new int[n];
        double[][][] b = new double[n][][];
        int k = 0;
        for (RowBatch rb : parts) {
            TestBatch p = (TestBatch) rb;
            System.arraycopy(p.ts, p.off, t, k, p.len);
            System.arraycopy(p.id, p.off, d, k, p.len);
            System.arraycopy(p.val, p.off, v, k, p.len);
            System.arraycopy(p.seq, p.off, s, k, p.len);
            System.arraycopy(p.op, p.off, o, k, p.len);
            System.arraycopy(p.book, p.off, b, k, p.len);
            k += p.len;
        }
        return new TestBatch(t, d, v, s, o, b, 0, n);
    }

    List<Row> rowsForTest() {
        List<Row> out = new ArrayList<>();
        for (int i = 0; i < len; i++) out.add(new Row(ts(i), id(i), val(i), seq(i), op(i), book(i)));
        return out;
    }

    static List<Long> ids(Page page) {
        List<Long> out = new ArrayList<>();
        for (Piece p : page.pieces()) {
            for (int k = 0; k < p.n(); k++) {
                int r = p.row(k);
                out.add(r < 0 ? null : ((TestBatch) p.batch()).id(r));
            }
        }
        return out;
    }

    static List<double[][]> books(Page page) {
        List<double[][]> out = new ArrayList<>();
        for (Piece p : page.pieces()) {
            for (int k = 0; k < p.n(); k++) {
                int r = p.row(k);
                out.add(r < 0 ? null : ((TestBatch) p.batch()).book(r));
            }
        }
        return out;
    }
}
