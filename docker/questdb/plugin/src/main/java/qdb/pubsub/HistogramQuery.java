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

    static void run(CairoEngine engine, SecurityContext security, String sql, long rid, long initialCredit, Sink sink) {
        String text = sql.trim().replaceAll(";$", "").trim();
        Histogram h;
        try {
            Subscribe filter = null;
            int where = Subscribe.findWhere(text);
            if (where >= 0) {
                filter = Subscribe.parseFilterClause(text.substring(where + 5));
                text = text.substring(0, where).trim();
            }
            String[] t = text.split("\\s+");
            if (t.length != 8 || !t[2].equalsIgnoreCase("FROM") || !t[4].equalsIgnoreCase("TO") || !t[6].equalsIgnoreCase("BUCKET")) {
                throw new IllegalArgumentException("usage: HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <width> [WHERE <symbol column> IN ('a', ...)]");
            }
            TableToken token = engine.getTableTokenIfExists(t[1].replace("\"", "").replace("'", ""));
            if (token == null) {
                throw new IllegalArgumentException("table does not exist: " + t[1]);
            }
            // unfiltered: any column grant suffices; filtered: the filter column must be granted too
            String denied = filter == null
                    ? GatewayAuth.authorizeCounts(security, token, t[1])
                    : GatewayAuth.authorizeColumn(security, token, filter.filterColumn);
            if (denied != null) {
                throw new IllegalArgumentException(denied);
            }
            long lo = Long.parseLong(t[3]), hi = Long.parseLong(t[5]), width = Long.parseLong(t[7]);
            h = filter == null
                    ? Histogram.compute(engine, token, lo, hi, width)
                    : Histogram.compute(engine, token, lo, hi, width, filter.filterColumn, filter.filterValues);
        } catch (Throwable e) {
            sink.error(rid, QwpConstants.STATUS_PARSE_ERROR, "HISTOGRAM failed: " + e.getMessage());
            return;
        }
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
