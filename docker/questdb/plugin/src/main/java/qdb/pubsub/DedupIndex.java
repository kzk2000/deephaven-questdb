package qdb.pubsub;

import java.util.Iterator;
import java.util.Map;
import java.util.TreeMap;

/**
 * Last published value per dedup key, for keys whose timestamp is inside the window.
 * <p>
 * The key's timestamp is part of the dedup key, so each key lives in exactly one
 * time bucket. Eviction drops whole buckets once they fall behind the watermark:
 * O(1) per bucket, no per-entry bookkeeping. 16 bytes per tracked row (plus load factor).
 */
final class DedupIndex {
    private static final int BUCKETS_PER_WINDOW = 8;
    private final TreeMap<Long, LongLongMap> buckets = new TreeMap<>();
    private final long window;
    private final long bucketSpan;
    private long maxTs = Long.MIN_VALUE;
    private long watermark = Long.MIN_VALUE;
    private long lastBucketId = Long.MIN_VALUE;
    private LongLongMap lastBucket;

    /** @param window in the table's timestamp units */
    DedupIndex(long window) {
        this.window = Math.max(window, BUCKETS_PER_WINDOW);
        this.bucketSpan = Math.max(1, this.window / BUCKETS_PER_WINDOW);
    }

    /** timestamps strictly below this are outside the window */
    long watermark() {
        return watermark;
    }

    void observe(long ts) {
        if (ts > maxTs) {
            maxTs = ts;
            long wm = ts - window;
            if (wm > watermark) {
                watermark = wm;
                long minBucket = Math.floorDiv(wm, bucketSpan);
                Iterator<Map.Entry<Long, LongLongMap>> it = buckets.entrySet().iterator();
                while (it.hasNext()) {
                    Map.Entry<Long, LongLongMap> e = it.next();
                    if (e.getKey() >= minBucket) {
                        break;
                    }
                    if (e.getValue() == lastBucket) {
                        lastBucket = null;
                        lastBucketId = Long.MIN_VALUE;
                    }
                    it.remove();
                }
            }
        }
    }

    private LongLongMap bucket(long ts, boolean create) {
        long id = Math.floorDiv(ts, bucketSpan);
        if (id == lastBucketId) {
            return lastBucket;
        }
        LongLongMap m = buckets.get(id);
        if (m == null) {
            if (!create) {
                return null;
            }
            m = new LongLongMap(1 << 14);
            buckets.put(id, m);
        }
        lastBucketId = id;
        lastBucket = m;
        return m;
    }

    /** @return the value hash last published for this key, or {@link LongLongMap#MISSING} */
    long get(long ts, long keyHash) {
        LongLongMap m = bucket(ts, false);
        return m == null ? LongLongMap.MISSING : m.get(keyHash);
    }

    void put(long ts, long keyHash, long valueHash) {
        if (ts >= watermark) {
            bucket(ts, true).put(keyHash, valueHash);
        }
    }

    long size() {
        long n = 0;
        for (LongLongMap m : buckets.values()) {
            n += m.size();
        }
        return n;
    }

    void clear() {
        buckets.clear();
        lastBucket = null;
        lastBucketId = Long.MIN_VALUE;
        maxTs = Long.MIN_VALUE;
        watermark = Long.MIN_VALUE;
    }
}
