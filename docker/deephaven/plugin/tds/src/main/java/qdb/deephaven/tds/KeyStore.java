package qdb.deephaven.tds;

import java.util.Iterator;
import java.util.Map;
import java.util.TreeMap;

/**
 * 64-bit hashes of every counted row key of the last {@code horizonTicks}, answering "was this key already in
 * the table?" for a late UPSERT ({@code qdb_op 2}) into a RANGE that is no longer in RAM, locally and in O(1)
 * (see {@link KeyProbe} for why QuestDB cannot answer it after the fact).
 *
 * <p>The key is the table's DEDUP upsert key ({@code table_columns().upsertKey}; QuestDB always includes the
 * designated timestamp), hashed by {@link RowBatch#keyHash}; a table without DEDUP keys falls back to all
 * scalar columns (but the plugin only emits UPSERT for DEDUP tables, so such a table does not need a store).
 * Rows enter when they are pushed (every op, also rows the index drops as already counted in history) and, for
 * history, from one key-column query at start ({@link #coveredFrom} is where that load began).
 *
 * <p>Layout: one primitive {@code long} open-addressing set (linear probing, any capacity, no boxing) per
 * {@code bucketTicks} of row timestamp (default 1 h); a key lives in the bucket of its own timestamp, so a
 * lookup touches one set. Whole buckets past the horizon are dropped by {@link #expire}; from then on
 * {@link #covers} is false for their timestamps and the index fails the table on an upsert there ("resync").
 *
 * <p>Memory: 8 bytes per slot. The newest bucket grows by doubling at load 0.8 (load 0.4-0.8 = 10-20 bytes per
 * key); a bucket that stops being the newest is {@link #seal sealed} (rehashed to load ~0.8, 10 bytes per key).
 * So steady state is about 8-16 bytes per row (measured 10.9 at 300 rows/s over 6 h: 6.48 M keys in 60 MB, see
 * {@code TdsCoreTests.key_store_300_rows_per_second_for_6_hours}). False positives: a 64-bit hash collision
 * makes a new key look known (probability about n^2 / 2^65 per bucket, ~1e-8 at 1 M keys per hour); the row is
 * then served as an unattributed extra in its own segment, never a shifted table.
 *
 * <p>Not thread safe: used under the index lock.
 */
public final class KeyStore {
    private static final double MAX_LOAD = 0.8;
    private static final long EMPTY = 0, ZERO_KEY = 0x5DEECE66DL; // hash 0 is stored as ZERO_KEY

    private final long horizonTicks, bucketTicks;
    private final TreeMap<Long, LongSet> buckets = new TreeMap<>();
    private long coveredFrom;
    private long newest = Long.MIN_VALUE;
    private long dropped;

    /**
     * @param horizonTicks keys are kept this long behind {@code now} (whole buckets)
     * @param bucketTicks bucket width (1 h in ns by default in the integration)
     * @param coveredFrom first timestamp whose keys are all recorded (where the history key load started, or
     *     the first live watermark when nothing was loaded)
     */
    public KeyStore(long horizonTicks, long bucketTicks, long coveredFrom) {
        if (bucketTicks <= 0 || horizonTicks <= 0) throw new IllegalArgumentException("horizon/bucket");
        this.horizonTicks = horizonTicks;
        this.bucketTicks = bucketTicks;
        this.coveredFrom = coveredFrom;
    }

    private long bucketOf(long ts) {
        return Math.floorDiv(ts, bucketTicks);
    }

    /** records the key hash of a row with timestamp {@code ts} (ignored below {@link #coveredFrom}) */
    public void add(long ts, long hash) {
        if (ts < coveredFrom) return;
        long b = bucketOf(ts);
        LongSet s = buckets.get(b);
        if (s == null) {
            s = new LongSet(1024);
            buckets.put(b, s);
            if (b > newest) {
                if (newest != Long.MIN_VALUE) {
                    LongSet prev = buckets.get(newest);
                    if (prev != null) prev.seal();
                }
                newest = b;
            }
        }
        s.add(hash);
    }

    /** true when the key was recorded (only meaningful where {@link #covers} is true) */
    public boolean contains(long ts, long hash) {
        LongSet s = buckets.get(bucketOf(ts));
        return s != null && s.contains(hash);
    }

    /** true when every key with this timestamp is recorded (inside the horizon and after the history load) */
    public boolean covers(long ts) {
        return ts >= coveredFrom;
    }

    public long coveredFrom() {
        return coveredFrom;
    }

    /** drops whole buckets that end at or before {@code now - horizon} */
    public void expire(long nowTicks) {
        long cut = nowTicks - horizonTicks;
        long firstKept = Math.floorDiv(cut, bucketTicks); // bucket containing cut is kept whole
        Iterator<Map.Entry<Long, LongSet>> it = buckets.entrySet().iterator();
        while (it.hasNext()) {
            Map.Entry<Long, LongSet> e = it.next();
            if (e.getKey() >= firstKept) break;
            dropped += e.getValue().size;
            it.remove();
        }
        coveredFrom = Math.max(coveredFrom, firstKept * bucketTicks);
    }

    /** rehashes every bucket but the newest to load ~0.8 (normally automatic when a newer bucket starts) */
    public void sealAll() {
        for (Map.Entry<Long, LongSet> e : buckets.entrySet()) {
            if (e.getKey() != newest) e.getValue().seal();
        }
    }

    public long size() {
        long n = 0;
        for (LongSet s : buckets.values()) n += s.size;
        return n;
    }

    /** heap of the slot arrays */
    public long bytes() {
        long n = 0;
        for (LongSet s : buckets.values()) n += 8L * s.table.length + 32;
        return n;
    }

    public int bucketCount() {
        return buckets.size();
    }

    /** keys dropped with expired buckets */
    public long dropped() {
        return dropped;
    }

    /** primitive long set, linear probing, any capacity (index by multiply-shift of the high 32 bits) */
    static final class LongSet {
        long[] table;
        int size;
        private boolean sealed;

        LongSet(int cap) {
            table = new long[Math.max(4, cap)];
        }

        private static long mix(long h) {
            h ^= h >>> 33;
            h *= 0xFF51AFD7ED558CCDL;
            h ^= h >>> 33;
            return h == EMPTY ? ZERO_KEY : h;
        }

        private static int slot(long h, int cap) {
            return (int) (((h >>> 32) * (long) cap) >>> 32);
        }

        void add(long hash) {
            long h = mix(hash);
            if (size + 1 > table.length * MAX_LOAD) rehash(sealed ? (int) Math.min(Integer.MAX_VALUE - 8, table.length * 1.25 + 4) : table.length * 2);
            if (insert(table, h)) size++;
        }

        boolean contains(long hash) {
            long h = mix(hash);
            long[] t = table;
            int i = slot(h, t.length);
            while (true) {
                long v = t[i];
                if (v == EMPTY) return false;
                if (v == h) return true;
                if (++i == t.length) i = 0;
            }
        }

        private static boolean insert(long[] t, long h) {
            int i = slot(h, t.length);
            while (true) {
                long v = t[i];
                if (v == EMPTY) {
                    t[i] = h;
                    return true;
                }
                if (v == h) return false;
                if (++i == t.length) i = 0;
            }
        }

        private void rehash(int cap) {
            long[] nt = new long[Math.max(cap, 4)];
            for (long v : table) {
                if (v != EMPTY) insert(nt, v);
            }
            table = nt;
        }

        /** shrinks to load ~0.8 (late keys can still be added: it grows by 25 % steps afterwards) */
        void seal() {
            if (sealed) return;
            sealed = true;
            int cap = (int) Math.min(Integer.MAX_VALUE - 8, (long) Math.ceil(size / MAX_LOAD) + 4);
            if (cap < table.length) rehash(cap);
        }
    }
}
