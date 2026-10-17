package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableReader;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.sql.PartitionFormat;
import io.questdb.cairo.vm.api.MemoryCR;
import io.questdb.std.LongList;

/**
 * Exact row counts per timestamp bucket *as of one WAL transaction*.
 * <p>
 * SQL cannot answer "as of transaction F": every query reads whatever is applied when it
 * runs, so a count raced against concurrent commits is ambiguous. A {@link TableReader} is an
 * MVCC snapshot pinned at {@link TableReader#getSeqTxn()} until reloaded, so counting through
 * it is exact. Counting is a binary search per bucket boundary on the designated timestamp
 * column (sorted within each native partition): O(buckets x log rows), no row scan.
 */
final class Histogram {
    final LongList buckets = new LongList(); // bucketStart, count, bucketStart, count, ...
    long seqTxn;
    long total;

    /**
     * @param lo    inclusive lower bound (table timestamp units)
     * @param hi    exclusive upper bound
     * @param width bucket width; bucket starts are epoch-aligned (like SAMPLE BY)
     */
    static Histogram compute(CairoEngine engine, TableToken token, long lo, long hi, long width) {
        if (width <= 0 || hi < lo) {
            throw new IllegalArgumentException("need FROM <= TO and BUCKET > 0");
        }
        Histogram h = new Histogram();
        try (TableReader r = engine.getReader(token)) {
            h.seqTxn = r.getSeqTxn();
            final int tsIndex = r.getMetadata().getTimestampIndex();
            if (tsIndex < 0) {
                throw new IllegalArgumentException("table has no designated timestamp");
            }
            for (int p = 0, n = r.getPartitionCount(); p < n; p++) {
                long pMin = r.getPartitionMinTimestampFromMetadata(p);
                long pMax = r.getPartitionMaxTimestampFromMetadata(p);
                if (pMax < lo || pMin >= hi) {
                    continue;
                }
                if (r.getPartitionFormatFromMetadata(p) == PartitionFormat.PARQUET) {
                    throw new UnsupportedOperationException("parquet partition in range; count over SQL instead");
                }
                long rows = r.openPartition(p);
                if (rows <= 0) {
                    continue;
                }
                MemoryCR ts = r.getColumn(TableReader.getPrimaryColumnIndex(r.getColumnBase(p), tsIndex));
                long i = lowerBound(ts, 0, rows, lo);
                while (i < rows) {
                    long t = ts.getLong(i << 3);
                    if (t >= hi) {
                        break;
                    }
                    long start = t - Math.floorMod(t, width);
                    long next = Math.min(start + width, hi);
                    long j = lowerBound(ts, i, rows, next);
                    h.add(start, j - i);
                    i = j;
                }
            }
        }
        return h;
    }

    private void add(long bucket, long n) {
        int sz = buckets.size();
        if (sz >= 2 && buckets.getQuick(sz - 2) == bucket) {
            buckets.setQuick(sz - 1, buckets.getQuick(sz - 1) + n); // same bucket across partitions
        } else {
            buckets.add(bucket);
            buckets.add(n);
        }
        total += n;
    }

    /** first index in [from, to) with ts >= value (timestamps ascending) */
    private static long lowerBound(MemoryCR ts, long from, long to, long value) {
        long l = from, h = to;
        while (l < h) {
            long m = (l + h) >>> 1;
            if (ts.getLong(m << 3) < value) {
                l = m + 1;
            } else {
                h = m;
            }
        }
        return l;
    }
}
