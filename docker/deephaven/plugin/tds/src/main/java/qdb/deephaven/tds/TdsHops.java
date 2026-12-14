package qdb.deephaven.tds;

import io.deephaven.base.clock.Clock;
import io.deephaven.engine.rowset.RowSet;
import io.deephaven.engine.table.ColumnSource;
import io.deephaven.engine.table.Table;
import io.deephaven.engine.table.TableUpdate;
import io.deephaven.engine.table.impl.InstrumentedTableUpdateListenerAdapter;
import io.deephaven.util.QueryConstants;
import org.HdrHistogram.Histogram;

import java.time.Instant;

/**
 * Per-hop latency of rows of a TDS table. The receiving thread stamps every published batch (positions
 * firstPos..firstPos+n, receive time, published time = after handleUpdate + requestRefresh); a listener on the
 * table stamps the end of the update cycle in which the rows are visible. Row timestamp = the designated
 * timestamp (the writer's stamp; the client receipt time is the receipt_timestamp column).
 * <pre>
 *   h_arrive   plugin receive - row timestamp   (client flush + QuestDB commit/apply + hub push + network)
 *   h_plugin   published - plugin receive       (decode, index.push, handleUpdate, requestRefresh)
 *   h_cycle    listener - published             (wait for / run of the update cycle until the listener fires)
 *   h_e2e      listener - row timestamp
 * </pre>
 */
public final class TdsHops {
    private static final long MAX = 60_000_000_000L;
    private static final int RING = 1 << 14;
    private final long[] rFirst = new long[RING], rN = new long[RING], rRecv = new long[RING], rPub = new long[RING];
    private volatile long head; // next slot
    private final Histogram arrive = new Histogram(MAX, 3), plugin = new Histogram(MAX, 3),
            cycle = new Histogram(MAX, 3), e2e = new Histogram(MAX, 3);
    private long rows, cycles;
    private InstrumentedTableUpdateListenerAdapter listener; // strong reference: the table holds listeners weakly

    /** receiving thread: a batch covering positions [first, first + n) was received at recvNs */
    long stamp(long first, long n, long recvNs) {
        long h = head;
        int i = (int) (h & (RING - 1));
        rFirst[i] = first;
        rN[i] = n;
        rRecv[i] = recvNs;
        rPub[i] = 0;
        head = h + 1;
        return h;
    }

    void published(long slot, long pubNs) {
        rPub[(int) (slot & (RING - 1))] = pubNs;
    }

    public synchronized void reset() {
        arrive.reset();
        plugin.reset();
        cycle.reset();
        e2e.reset();
        rows = 0;
        cycles = 0;
    }

    private static void rec(Histogram h, long v) {
        if (v >= 0 && v < MAX) {
            h.recordValue(v);
        }
    }

    /** attach a listener to the TDS table (call from a thread with the usual DH context) */
    public void attach(Table t, String tsColumn) {
        final ColumnSource<Long> ts = t.getColumnSource(tsColumn, Instant.class).reinterpret(long.class);
        listener = new InstrumentedTableUpdateListenerAdapter("tds-hops", t, false) {
            @Override
            public void onUpdate(TableUpdate upstream) {
                final long now = Clock.system().currentTimeNanos();
                final RowSet added = upstream.added();
                if (added.isEmpty()) {
                    return;
                }
                synchronized (TdsHops.this) {
                    cycles++;
                    added.forAllRowKeys(k -> {
                        long v = ts.getLong(k);
                        if (v == QueryConstants.NULL_LONG) {
                            return;
                        }
                        rows++;
                        rec(e2e, now - v);
                        long h = head;
                        for (long s = h - 1; s >= 0 && s >= h - 256; s--) {
                            int i = (int) (s & (RING - 1));
                            if (k >= rFirst[i] && k < rFirst[i] + rN[i]) {
                                long pub = rPub[i];
                                if (pub > 0) {
                                    rec(arrive, rRecv[i] - v);
                                    rec(plugin, pub - rRecv[i]);
                                    rec(cycle, now - pub);
                                }
                                break;
                            }
                        }
                    });
                }
            }
        };
        t.addUpdateListener(listener);
    }

    private static String line(String name, Histogram h) {
        if (h.getTotalCount() == 0) {
            return name + ": no rows";
        }
        return String.format("%-9s p50=%7.2f p90=%7.2f p99=%7.2f p99.9=%7.2f max=%7.2f ms (n=%d)", name,
                h.getValueAtPercentile(50) / 1e6, h.getValueAtPercentile(90) / 1e6,
                h.getValueAtPercentile(99) / 1e6, h.getValueAtPercentile(99.9) / 1e6, h.getMaxValue() / 1e6,
                h.getTotalCount());
    }

    public synchronized String report() {
        return "rows=" + rows + " cycles=" + cycles + "\n" + line("arrive", arrive) + "\n" + line("plugin", plugin)
                + "\n" + line("cycle", cycle) + "\n" + line("e2e", e2e);
    }
}
