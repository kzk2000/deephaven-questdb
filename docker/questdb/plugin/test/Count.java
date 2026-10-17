import io.questdb.client.cutlass.qwp.client.*;
import java.util.Arrays;
public class Count {
    public static void main(String[] a) throws Exception {
        final long[] lat = new long[4_000_000]; final int[] n = {0}; final long[] ops = new long[4];
        final long[] last = {System.currentTimeMillis()};
        try (QwpQueryClient c = QwpQueryClient.newPlainText(a[0], Integer.parseInt(a[1]))) {
            c.connect();
            Thread t = new Thread(() -> c.execute(a[2], new QwpColumnBatchHandler() {
                public void onBatch(QwpColumnBatch b) {
                    long now = System.currentTimeMillis() * 1000;
                    int cols = b.getColumnCount();
                    b.forEachRow(r -> {
                        long ts = r.getLongValue(0);
                        if (n[0] < lat.length) lat[n[0]] = now - ts;
                        n[0]++;
                        ops[r.getByteValue(cols - 2)]++;
                    });
                }
                public void onEnd(long total) { System.out.println("END " + total); }
                public void onError(byte st, String m) { System.out.println("ERROR " + st + " " + m); }
            }));
            t.setDaemon(true); t.start();
            Thread.sleep(Long.parseLong(a[3]) * 1000);
            int k = Math.min(n[0], lat.length);
            long[] s = Arrays.copyOf(lat, k); Arrays.sort(s);
            System.out.printf("rows=%d insert=%d update=%d upsert=%d snapshot=%d%n", n[0], ops[0], ops[1], ops[2], ops[3]);
            if (k > 0) System.out.printf("ingest-ts -> client latency ms: p50=%.2f p99=%.2f max=%.2f%n", s[k/2]/1000.0, s[(int)(k*0.99)]/1000.0, s[k-1]/1000.0);
            System.exit(0);
        }
    }
}
