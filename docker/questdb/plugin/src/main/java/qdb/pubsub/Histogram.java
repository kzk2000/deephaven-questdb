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
    /** most buckets this result may hold (see {@link #add}) */
    private long maxBuckets = Long.MAX_VALUE;

    /**
     * @param lo    inclusive lower bound (table timestamp units)
     * @param hi    exclusive upper bound
     * @param width bucket width; bucket starts are epoch-aligned (like SAMPLE BY)
     */
    static Histogram compute(CairoEngine engine, TableToken token, long lo, long hi, long width, long maxBuckets) {
        return compute(engine, token, lo, hi, width, null, null, 0, maxBuckets, () -> false);
    }

    /**
     * Like {@link #compute(CairoEngine, TableToken, long, long, long, long)}, counting only rows whose SYMBOL
     * column {@code column} is one of {@code values} (null column = no filter). The values are resolved to
     * symbol keys once, through the pinned reader's own symbol map (unknown values match nothing); each
     * bucket's rows are then counted by scanning that column's int keys between the bucket's row
     * boundaries (found by the same binary search). Buckets without a match are not listed.
     * <p>
     * The filtered scan touches one int per row of the range, so it is capped: once the rows it would
     * read exceed {@code maxRows} (0 = no cap) it fails before reading the bucket that crosses the cap
     * (see {@link Guards#rowCapExceeded}). {@code cancelled} is polled per bucket and ends the scan early.
     * Either way the result may hold at most {@code maxBuckets} non-empty buckets: a tiny BUCKET over a
     * big range would otherwise build (and send) one entry per row.
     */
    static Histogram compute(CairoEngine engine, TableToken token, long lo, long hi, long width,
                             String column, java.util.List<String> values, long maxRows, long maxBuckets,
                             java.util.function.BooleanSupplier cancelled) {
        if (width <= 0 || hi < lo) {
            throw new IllegalArgumentException("need FROM <= TO and BUCKET > 0");
        }
        Histogram h = new Histogram();
        h.maxBuckets = maxBuckets;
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
                // A COMPOSITE partition (10.3.0 merge-append) is several pieces over one set of column
                // files: each piece is sorted and sits at its own file rows, and the pieces follow each
                // other in timestamp order. A plain partition is one piece at file rows [0, rows).
                final boolean composite = r.getTxFile().isPartitionComposite(p);
                final io.questdb.cairo.PartitionGeometry g = composite ? r.getGeometry() : null;
                // column tops are FILE rows: compare them with the file extent, not the live row count
                final long extent = composite ? g.getLiveFileExtent(p) : rows;
                MemoryCR ts = r.getColumn(TableReader.getPrimaryColumnIndex(r.getColumnBase(p), tsIndex));
                MemoryCR sym = null;
                long top = 0;
                if (wanted != null) {
                    top = r.getColumnTop(r.getColumnBase(p), colIndex);
                    if (top >= extent) {
                        continue; // column added after every row of this partition: all NULL
                    }
                    sym = r.getColumn(TableReader.getPrimaryColumnIndex(r.getColumnBase(p), colIndex));
                }
                final int pieces = composite ? g.getPieceCount(p) : 1;
                for (int k = 0; k < pieces; k++) {
                    long a = composite ? g.getPieceRowOffset(p, k) : 0;
                    long b = composite ? a + g.getPieceRowCount(p, k) : rows;
                    scanned = h.countRun(ts, sym, top, wanted, a, b, lo, hi, width, scanned, maxRows, cancelled);
                }
            }
        }
        return h;
    }

    /**
     * Counts one sorted run of file rows [a, b) into the buckets; returns the updated scan count.
     * {@code top} is the filter column's column top (a file row): rows below it are NULL.
     */
    private long countRun(MemoryCR ts, MemoryCR sym, long top, boolean[] wanted, long a, long b,
                          long lo, long hi, long width, long scanned, long maxRows,
                          java.util.function.BooleanSupplier cancelled) {
        long i = lowerBound(ts, a, b, lo);
        while (i < b) {
            long t = ts.getLong(i << 3);
            if (t >= hi) {
                break;
            }
            long start = t - Math.floorMod(t, width);
            long next = Math.min(start + width, hi);
            long j = lowerBound(ts, i, b, next);
            if (wanted == null) {
                add(start, j - i);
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
                    add(start, c);
                }
            }
            i = j;
        }
        return scanned;
    }

    private void add(long bucket, long n) {
        // Runs arrive in timestamp order, so the bucket is the last one or a new one; a run that
        // starts below the last bucket (overlapping pieces) is merged into its existing entry.
        int sz = buckets.size();
        int at = sz - 2;
        while (at >= 0 && buckets.getQuick(at) > bucket) {
            at -= 2;
        }
        if (at >= 0 && buckets.getQuick(at) == bucket) {
            buckets.setQuick(at + 1, buckets.getQuick(at + 1) + n); // same bucket across partitions or pieces
        } else {
            if (sz / 2 >= maxBuckets) {
                throw new IllegalStateException("HISTOGRAM would return more than " + maxBuckets
                        + " buckets (pubsub.histogram.max.buckets); widen BUCKET or narrow FROM/TO");
            }
            buckets.add(bucket);
            buckets.add(n);
            for (int x = buckets.size() - 2; x > at + 2; x -= 2) { // keep ascending order
                buckets.setQuick(x, buckets.getQuick(x - 2));
                buckets.setQuick(x + 1, buckets.getQuick(x - 1));
            }
            buckets.setQuick(at + 2, bucket);
            buckets.setQuick(at + 3, n);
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
