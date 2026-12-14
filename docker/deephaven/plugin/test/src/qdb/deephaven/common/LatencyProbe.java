package qdb.deephaven.common;

import io.deephaven.base.clock.Clock;
import io.deephaven.engine.rowset.RowSet;
import io.deephaven.engine.table.ColumnSource;
import io.deephaven.engine.table.Table;
import io.deephaven.engine.table.TableUpdate;
import io.deephaven.engine.table.impl.InstrumentedTableUpdateListenerAdapter;
import org.HdrHistogram.Histogram;

import java.time.Instant;

/**
 * Measures, inside Deephaven, how old each added row is when a listener sees it:
 * now - row's timestamp column. This is what any downstream table/listener/UI experiences.
 */
public final class LatencyProbe {
    private final Histogram hist = new Histogram(60_000_000_000L, 3); // ns, up to 60 s
    private final String tsColumn;
    private final Object listener;
    private long rows;
    private long cycles;

    private LatencyProbe(Table t, String tsColumn) {
        this.tsColumn = tsColumn;
        final ColumnSource<Long> ts = t.getColumnSource(tsColumn, Instant.class).reinterpret(long.class);
        InstrumentedTableUpdateListenerAdapter l = new InstrumentedTableUpdateListenerAdapter("latency-probe", t, false) {
            @Override
            public void onUpdate(TableUpdate upstream) {
                final long now = Clock.system().currentTimeNanos();
                final RowSet added = upstream.added();
                if (added.isEmpty()) {
                    return;
                }
                synchronized (LatencyProbe.this) {
                    cycles++;
                    added.forAllRowKeys(k -> {
                        long v = ts.getLong(k);
                        if (v != io.deephaven.util.QueryConstants.NULL_LONG) {
                            long lag = now - v;
                            if (lag >= 0 && lag < 60_000_000_000L) {
                                hist.recordValue(lag);
                            }
                            rows++;
                        }
                    });
                }
            }
        };
        t.addUpdateListener(l);
        this.listener = l;
    }

    public static LatencyProbe attach(Table t, String tsColumn) {
        return new LatencyProbe(t, tsColumn);
    }

    public synchronized void reset() {
        hist.reset();
        rows = 0;
        cycles = 0;
    }

    public synchronized String report(String label) {
        if (hist.getTotalCount() == 0) {
            return label + ": no rows";
        }
        return String.format("%s: rows=%d cycles=%d  age when seen (ms): p50=%.2f p90=%.2f p99=%.2f p99.9=%.2f max=%.2f",
                label, rows, cycles,
                hist.getValueAtPercentile(50) / 1e6, hist.getValueAtPercentile(90) / 1e6,
                hist.getValueAtPercentile(99) / 1e6, hist.getValueAtPercentile(99.9) / 1e6,
                hist.getMaxValue() / 1e6);
    }
}
