package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.ColumnType;
import io.questdb.cairo.SecurityContext;
import io.questdb.cairo.TableToken;
import io.questdb.cairo.sql.Record;
import io.questdb.cutlass.qwp.codec.QwpEgressColumnDef;
import io.questdb.cutlass.qwp.protocol.QwpConstants;
import io.questdb.std.ObjList;

/**
 * {@code HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <width> [WHERE <symbol col> IN ('a', ...)]} (table timestamp units): exact
 * row counts per bucket as of one WAL transaction (see {@link Histogram}). Columns
 * bucket, n, seq_txn; a final row (bucket NULL, n = total) carries the transaction even
 * when every bucket is empty. A finite result: ends with RESULT_END.
 */
final class HistogramQuery {
    static final String KEYWORD = "HISTOGRAM";

    /** What the query needs from the connection that carries its result. */
    interface Sink {
        /** Ends the request with a QUERY_ERROR. */
        void error(long requestId, byte status, String message);

        /** Starts a finite result with these columns. */
        void beginFinite(ObjList<QwpEgressColumnDef> defs, long initialCredit);

        void appendRow(Record row);

        /** All rows appended; RESULT_END follows once they are drained. */
        void endFinite(long rows);
    }

    private HistogramQuery() {
    }

    static boolean matches(CharSequence sql) {
        return sql.length() >= KEYWORD.length() && sql.subSequence(0, KEYWORD.length()).toString().equalsIgnoreCase(KEYWORD);
    }

    /**
     * Parses and authorizes on the calling (pub/sub) thread. An unfiltered query is O(buckets x log n) and
     * is answered right here. A filtered one scans a column, so it goes to {@code pool} and the result
     * comes back through the returned job ({@link #deliver}); null = already answered (or failed).
     */
    static HistogramJob run(CairoEngine engine, SecurityContext security, String sql, long rid, long initialCredit,
                            Sink sink, java.util.concurrent.Executor pool, long maxRows, long maxBuckets) {
        String text = sql.trim().replaceAll(";$", "").trim();
        TableToken token;
        Subscribe filter = null;
        long lo, hi, width;
        try {
            int where = Subscribe.findWhere(text);
            if (where >= 0) {
                filter = Subscribe.parseFilterClause(text.substring(where + 5));
                text = text.substring(0, where).trim();
            }
            String[] t = text.split("\\s+");
            if (t.length != 8 || !t[2].equalsIgnoreCase("FROM") || !t[4].equalsIgnoreCase("TO") || !t[6].equalsIgnoreCase("BUCKET")) {
                throw new IllegalArgumentException("usage: HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <width> [WHERE <symbol column> IN ('a', ...)]");
            }
            final String asked = t[1].replace("\"", "").replace("'", "");
            token = engine.getTableTokenIfExists(asked);
            if (token == null) {
                throw new IllegalArgumentException(GatewayAuth.missingTable(security, asked));
            }
            // unfiltered: any column grant suffices; filtered: the filter column must be granted too
            String denied = filter == null
                    ? GatewayAuth.authorizeCounts(security, token, t[1])
                    : GatewayAuth.authorizeColumn(security, token, filter.filterColumn);
            if (denied != null) {
                throw new IllegalArgumentException(denied);
            }
            lo = Long.parseLong(t[3]);
            hi = Long.parseLong(t[5]);
            width = Long.parseLong(t[7]);
            if (width <= 0 || hi < lo) {
                throw new IllegalArgumentException("need FROM <= TO and BUCKET > 0");
            }
        } catch (Throwable e) {
            sink.error(rid, QwpConstants.STATUS_PARSE_ERROR, "HISTOGRAM failed: " + e.getMessage());
            return null;
        }
        if (filter == null) {
            Histogram h;
            try {
                h = Histogram.compute(engine, token, lo, hi, width, maxBuckets);
            } catch (Throwable e) {
                sink.error(rid, QwpConstants.STATUS_PARSE_ERROR, "HISTOGRAM failed: " + e.getMessage());
                return null;
            }
            emit(h, rid, initialCredit, sink);
            return null;
        }
        final HistogramJob job = new HistogramJob(rid, initialCredit);
        final String column = filter.filterColumn;
        final java.util.List<String> values = filter.filterValues;
        final TableToken tok = token;
        final long l = lo, u = hi, w = width;
        try {
            pool.execute(() -> {
                try {
                    job.complete(Histogram.compute(engine, tok, l, u, w, column, values, maxRows, maxBuckets, job::isCancelled));
                } catch (Throwable e) {
                    job.fail("HISTOGRAM failed: " + e.getMessage());
                }
            });
        } catch (java.util.concurrent.RejectedExecutionException e) {
            sink.error(rid, QwpConstants.STATUS_PARSE_ERROR, "HISTOGRAM failed: too many filtered HISTOGRAMs running; retry shortly");
            return null;
        }
        return job;
    }

    /** Pub/sub thread: hands a finished job's outcome to the connection (once). */
    static void deliver(HistogramJob job, Sink sink) {
        if (!job.take()) {
            return;
        }
        if (job.error() != null) {
            sink.error(job.requestId, QwpConstants.STATUS_PARSE_ERROR, job.error());
        } else {
            emit(job.result(), job.requestId, job.initialCredit, sink);
        }
    }

    private static void emit(Histogram h, long rid, long initialCredit, Sink sink) {
        ObjList<QwpEgressColumnDef> d = new ObjList<>();
        for (String name : new String[]{"bucket", "n", "seq_txn"}) {
            QwpEgressColumnDef def = new QwpEgressColumnDef();
            def.of(name, ColumnType.LONG);
            d.add(def);
        }
        sink.beginFinite(d, initialCredit);
        LongRecord rec = new LongRecord();
        for (int i = 0, n = h.buckets.size(); i < n; i += 2) {
            rec.v0 = h.buckets.getQuick(i);
            rec.v1 = h.buckets.getQuick(i + 1);
            rec.v2 = h.seqTxn;
            sink.appendRow(rec);
        }
        rec.v0 = Long.MIN_VALUE;
        rec.v1 = h.total;
        rec.v2 = h.seqTxn;
        sink.appendRow(rec);
        sink.endFinite(h.buckets.size() / 2 + 1);
    }

    private static final class LongRecord implements Record {
        long v0, v1, v2;

        @Override
        public long getLong(int col) {
            return col == 0 ? v0 : col == 1 ? v1 : v2;
        }
    }
}
