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
        return compute(engine, token, lo, hi, width, null, null, 0, () -> false);
    }

    /**
     * Like {@link #compute(CairoEngine, TableToken, long, long, long)}, counting only rows whose SYMBOL
     * column {@code column} is one of {@code values} (null column = no filter). The values are resolved to
     * symbol keys once, through the pinned reader's own symbol map (unknown values match nothing); each
     * bucket's rows are then counted by scanning that column's int keys between the bucket's row
     * boundaries (found by the same binary search). Buckets without a match are not listed.
     * <p>
     * The filtered scan touches one int per row of the range, so it is capped: once the rows it would
     * read exceed {@code maxRows} (0 = no cap) it fails before reading the bucket that crosses the cap
     * (see {@link Guards#rowCapExceeded}). {@code cancelled} is polled per bucket and ends the scan early.
     */
    static Histogram compute(CairoEngine engine, TableToken token, long lo, long hi, long width,
                             String column, java.util.List<String> values, long maxRows,
                             java.util.function.BooleanSupplier cancelled) {
        if (width <= 0 || hi < lo) {
            throw new IllegalArgumentException("need FROM <= TO and BUCKET > 0");
        }
        Histogram h = new Histogram();
        long scanned = 0;
        try (TableReader r = engine.getReader(token)) {
            h.seqTxn = r.getSeqTxn();
            final int tsIndex = r.getMetadata().getTimestampIndex();
            if (tsIndex < 0) {
                throw new IllegalArgumentException("table has no designated timestamp");
            }
            final int colIndex;
            final boolean[] wanted;
            if (column == null) {
                colIndex = -1;
                wanted = null;
            } else {
                colIndex = r.getMetadata().getColumnIndexQuiet(column);
                if (colIndex < 0 || io.questdb.cairo.ColumnType.tagOf(r.getMetadata().getColumnType(colIndex)) != io.questdb.cairo.ColumnType.SYMBOL) {
                    throw new IllegalArgumentException("WHERE needs a SYMBOL column of " + token.getTableName() + ": " + column);
                }
                io.questdb.cairo.SymbolMapReader sm = r.getSymbolMapReader(colIndex);
                wanted = new boolean[sm.getSymbolCount()];
                for (int k = 0, m = values.size(); k < m; k++) {
                    int key = sm.keyOf(values.get(k));
                    if (key >= 0 && key < wanted.length) {
                        wanted[key] = true;
                    }
                }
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
                MemoryCR sym = null;
                long top = 0;
                if (wanted != null) {
                    top = r.getColumnTop(r.getColumnBase(p), colIndex);
                    if (top >= rows) {
                        continue; // column added after every row of this partition: all NULL
                    }
                    sym = r.getColumn(TableReader.getPrimaryColumnIndex(r.getColumnBase(p), colIndex));
                }
                long i = lowerBound(ts, 0, rows, lo);
                while (i < rows) {
                    long t = ts.getLong(i << 3);
                    if (t >= hi) {
                        break;
                    }
                    long start = t - Math.floorMod(t, width);
                    long next = Math.min(start + width, hi);
                    long j = lowerBound(ts, i, rows, next);
                    if (wanted == null) {
                        h.add(start, j - i);
                    } else {
                        long from = Math.max(i, top);
                        if (j > from) {
                            if (Guards.rowCapExceeded(scanned, j - from, maxRows)) {
                                throw new IllegalStateException("filtered HISTOGRAM would read more than " + maxRows
                                        + " rows (pubsub.histogram.max.rows); narrow FROM/TO or use SQL");
                            }
                            scanned += j - from;
                        }
                        if (cancelled.getAsBoolean()) {
                            throw new IllegalStateException("cancelled");
                        }
                        long c = 0;
                        for (long x = from; x < j; x++) {
                            int key = sym.getInt((x - top) << 2);
                            if (key >= 0 && key < wanted.length && wanted[key]) {
                                c++;
                            }
                        }
                        if (c > 0) {
                            h.add(start, c);
                        }
                    }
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
