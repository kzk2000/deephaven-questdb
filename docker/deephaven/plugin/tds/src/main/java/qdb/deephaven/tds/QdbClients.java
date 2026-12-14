package qdb.deephaven.tds;

import io.questdb.client.cutlass.qwp.client.QwpColumnBatch;
import io.questdb.client.cutlass.qwp.client.QwpColumnBatchHandler;
import io.questdb.client.cutlass.qwp.client.QwpQueryClient;
import qdb.deephaven.common.QdbToken;

import java.io.IOException;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Consumer;

/**
 * Small pool of QWP query clients on the query port (page reads, applied txn) plus one-off clients on the
 * pub/sub port (HISTOGRAM). No lock is held while a query runs: a client is borrowed for its duration only.
 */
final class QdbClients {
    private final String host;
    private final int queryPort, pubsubPort;
    private final ArrayBlockingQueue<QwpQueryClient> idle;
    private final AtomicInteger open = new AtomicInteger();
    private final int max;

    QdbClients(String host, int queryPort, int pubsubPort, int poolSize) {
        this.host = host;
        this.queryPort = queryPort;
        this.pubsubPort = pubsubPort;
        this.max = poolSize;
        this.idle = new ArrayBlockingQueue<>(poolSize);
    }

    private static QwpQueryClient connect(String host, int port) {
        QwpQueryClient c = QwpQueryClient.newPlainText(host, port);
        String token = QdbToken.get();
        if (token != null) {
            c.withBearerToken(token);
        }
        c.connect();
        return c;
    }

    private QwpQueryClient borrow() throws InterruptedException {
        QwpQueryClient c = idle.poll();
        if (c != null) {
            return c;
        }
        if (open.incrementAndGet() <= max) {
            try {
                return connect(host, queryPort);
            } catch (RuntimeException e) {
                open.decrementAndGet();
                throw e;
            }
        }
        open.decrementAndGet();
        return idle.take();
    }

    /** runs {@code sql} on a pooled client, batches to {@code sink}; a failing client is dropped */
    void query(String sql, Consumer<QwpColumnBatch> sink) throws IOException {
        QwpQueryClient c;
        try {
            c = borrow();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IOException(e);
        }
        boolean ok = false;
        try {
            runOn(c, sql, sink);
            ok = true;
        } finally {
            if (ok) {
                idle.offer(c);
            } else {
                open.decrementAndGet();
                try {
                    c.close();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    /** closes the pooled connections (those borrowed right now close when their query ends and fails or is dropped) */
    void close() {
        QwpQueryClient c;
        while ((c = idle.poll()) != null) {
            open.decrementAndGet();
            try {
                c.close();
            } catch (Throwable ignored) {
            }
        }
    }

    /** a query on the pub/sub port (HISTOGRAM) on its own connection */
    void queryPubsub(String sql, Consumer<QwpColumnBatch> sink) throws IOException {
        try (QwpQueryClient c = connect(host, pubsubPort)) {
            runOn(c, sql, sink);
        }
    }

    private static void runOn(QwpQueryClient c, String sql, Consumer<QwpColumnBatch> sink) throws IOException {
        final String[] err = new String[1];
        c.execute(sql, new QwpColumnBatchHandler() {
            @Override
            public void onBatch(QwpColumnBatch b) {
                sink.accept(b);
            }

            @Override
            public void onEnd(long totalRows) {
            }

            @Override
            public void onError(byte status, String message) {
                err[0] = message;
            }
        });
        if (err[0] != null) {
            throw new IOException("QuestDB: " + err[0] + " [" + sql + "]");
        }
    }

    long appliedTxn(String table) throws IOException {
        long[] out = {-1};
        query("SELECT writerTxn FROM wal_tables() WHERE name = '" + table.replace("'", "''") + "'", b -> {
            if (b.getRowCount() > 0) {
                out[0] = b.getLongValue(0, 0);
            }
        });
        if (out[0] < 0) {
            throw new IOException("no wal_tables() row for " + table);
        }
        return out[0];
    }

    /** HISTOGRAM result: (bucket start, count) pairs without the total row, and the txn it was pinned at */
    record Histogram(long[] starts, long[] counts, long txn) {
    }

    Histogram histogram(String table, long lo, long hi, long bucket) throws IOException {
        return histogram(table, lo, hi, bucket, null);
    }

    /**
     * @param where null, or a symbol filter ({@code "sym" IN ('a','b')}): needs a plugin whose HISTOGRAM accepts
     *     {@code ... BUCKET <w> WHERE <symbol col> IN (...)}; an older plugin answers with its usage message
     *     ({@link #isUnsupported})
     */
    Histogram histogram(String table, long lo, long hi, long bucket, String where) throws IOException {
        List<long[]> rows = new ArrayList<>();
        long[] txn = {-1};
        String q = "HISTOGRAM " + table + " FROM " + lo + " TO " + hi + " BUCKET " + bucket
                + (where == null ? "" : " WHERE " + where);
        queryPubsub(q, b -> {
            int cb = -1, cn = -1, cs = -1;
            for (int c = 0; c < b.getColumnCount(); c++) {
                switch (b.getColumnName(c)) {
                    case "bucket" -> cb = c;
                    case "n" -> cn = c;
                    case "seq_txn" -> cs = c;
                    default -> {
                    }
                }
            }
            for (int r = 0; r < b.getRowCount(); r++) {
                if (b.isNull(cb, r)) { // the total row
                    txn[0] = b.getLongValue(cs, r);
                } else {
                    rows.add(new long[]{b.getLongValue(cb, r), b.getLongValue(cn, r)});
                }
            }
        });
        if (txn[0] < 0) {
            throw new IOException("HISTOGRAM returned no total row");
        }
        long[] s = new long[rows.size()], n = new long[rows.size()];
        for (int i = 0; i < s.length; i++) {
            s[i] = rows.get(i)[0];
            n[i] = rows.get(i)[1];
        }
        return new Histogram(s, n, txn[0]);
    }

    /** the plugin did not understand the statement (an older plugin: no HISTOGRAM WHERE / no PROGRESS) */
    static boolean isUnsupported(Throwable e) {
        for (Throwable t = e; t != null; t = t.getCause()) {
            String m = String.valueOf(t.getMessage());
            if (m.contains("usage:") || m.contains("only accepts")) {
                return true;
            }
        }
        return false;
    }

    /** (long, long) rows of a two-column query (bucket counts over SQL) */
    long[][] pairs(String sql) throws IOException {
        List<long[]> rows = new ArrayList<>();
        query(sql, b -> {
            for (int r = 0; r < b.getRowCount(); r++) {
                rows.add(new long[]{b.getLongValue(0, r), b.getLongValue(1, r)});
            }
        });
        return rows.toArray(new long[0][]);
    }
}
