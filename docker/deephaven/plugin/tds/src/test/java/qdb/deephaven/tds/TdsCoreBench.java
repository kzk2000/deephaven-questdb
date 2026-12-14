package qdb.deephaven.tds;

import java.util.Arrays;
import java.util.Random;

/**
 * Fold micro-benchmark: LiveIndex.push (sort + split + fold, settle 0) of batches of 1, 10, 100, 1000 rows
 * with mildly out-of-order timestamps; reports rows/s and p50/p99/max per-batch latency.
 */
public final class TdsCoreBench {
    static TestBatch batch(Random rnd, long now, int n, long idBase, boolean orderbook) {
        long[] ts = new long[n], id = new long[n], val = new long[n], seq = new long[n];
        int[] op = new int[n];
        double[][][] book = new double[n][][];
        for (int i = 0; i < n; i++) {
            ts[i] = now - rnd.nextInt(2000) - 1000L * 0; // up to 2 us out of order, all below now
            id[i] = idBase + i;
            val[i] = rnd.nextInt(100);
            seq[i] = 1;
            if (orderbook) book[i] = new double[][] {new double[20], new double[20]};
        }
        return new TestBatch(ts, id, val, seq, op, book, 0, n);
    }

    public static void main(String[] args) {
        System.out.println("batch  rows/s        p50 us    p99 us    max us   late%");
        for (int n : new int[] {1, 10, 100, 1000}) {
            for (int round = 0; round < 2; round++) { // round 0 warms up
                LiveIndex.Config c = new LiveIndex.Config(TestBatch.FULL, 0, 0,
                        new HistoryIndex.Bounds(new long[] {0}, new long[] {0}));
                c.settleTicks = 0;
                c.hotBudgetRows = 200_000;
                LiveIndex idx = new LiveIndex(c);
                Random rnd = new Random(1);
                int batches = Math.max(2000, 400_000 / n);
                long[] lat = new long[batches];
                long now = 1_000_000_000L, id = 0;
                TestBatch[] pre = new TestBatch[batches]; // build outside the timing
                for (int k = 0; k < batches; k++) {
                    now += 50_000; // 50 us between batches
                    pre[k] = batch(rnd, now, n, id, false);
                    id += n;
                }
                now = 1_000_000_000L;
                long t0 = System.nanoTime();
                for (int k = 0; k < batches; k++) {
                    now += 50_000;
                    long a = System.nanoTime();
                    idx.push(pre[k], now);
                    lat[k] = System.nanoTime() - a;
                }
                long total = System.nanoTime() - t0;
                if (round == 0) continue;
                Arrays.sort(lat);
                double rows = (double) batches * n;
                System.out.printf("%5d  %,12.0f  %8.1f  %8.1f  %8.1f  %5.1f%n", n, rows / (total / 1e9),
                        lat[batches / 2] / 1e3, lat[(int) (batches * 0.99)] / 1e3, lat[batches - 1] / 1e3,
                        100.0 * idx.lateRows() / rows);
            }
        }
    }
}
