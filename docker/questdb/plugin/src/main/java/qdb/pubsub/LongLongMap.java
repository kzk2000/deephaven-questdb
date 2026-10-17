package qdb.pubsub;

/**
 * Open-addressing long -> long map, linear probing, no boxing.
 * Key 0 is reserved as the empty marker; callers never pass 0 (hashes are remapped).
 */
final class LongLongMap {
    static final long MISSING = 0L;
    private static final double LOAD = 0.6;
    private long[] keys;
    private long[] values;
    private int mask;
    private int size;
    private int resizeAt;

    LongLongMap(int initialCapacity) {
        int cap = Integer.highestOneBit(Math.max(16, (int) (initialCapacity / LOAD)) - 1) << 1;
        alloc(cap);
    }

    private void alloc(int cap) {
        keys = new long[cap];
        values = new long[cap];
        mask = cap - 1;
        resizeAt = (int) (cap * LOAD);
    }

    private static int slot(long key, int mask) {
        // keys are already well-mixed hashes
        return (int) (key ^ (key >>> 32)) & mask;
    }

    long get(long key) {
        final long[] k = keys;
        int i = slot(key, mask);
        while (true) {
            long kk = k[i];
            if (kk == key) {
                return values[i];
            }
            if (kk == 0) {
                return MISSING;
            }
            i = (i + 1) & mask;
        }
    }

    void put(long key, long value) {
        int i = slot(key, mask);
        while (true) {
            long kk = keys[i];
            if (kk == key) {
                values[i] = value;
                return;
            }
            if (kk == 0) {
                keys[i] = key;
                values[i] = value;
                if (++size >= resizeAt) {
                    grow();
                }
                return;
            }
            i = (i + 1) & mask;
        }
    }

    int size() {
        return size;
    }

    void clear() {
        java.util.Arrays.fill(keys, 0L);
        size = 0;
    }

    private void grow() {
        long[] ok = keys, ov = values;
        alloc(ok.length << 1);
        size = 0;
        for (int i = 0; i < ok.length; i++) {
            if (ok[i] != 0) {
                put(ok[i], ov[i]);
            }
        }
    }
}
