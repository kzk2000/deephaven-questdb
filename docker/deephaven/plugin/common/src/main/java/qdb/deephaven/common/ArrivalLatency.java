package qdb.deephaven.common;

import org.HdrHistogram.Histogram;

/** Age of rows when they arrive from QuestDB (before Deephaven): splits push latency from engine latency. */
public final class ArrivalLatency {
    private static final long MAX_NS = 60_000_000_000L;
    private final Histogram hist = new Histogram(MAX_NS, 3);

    /** Records one age in ns; values outside [0, 60 s) are ignored. Caller batches under {@link #lock()}. */
    public void record(long ageNanos) {
        if (ageNanos >= 0 && ageNanos < MAX_NS) {
            hist.recordValue(ageNanos);
        }
    }

    /** monitor guarding {@link #record} (one lock per batch, not per row) */
    public Object lock() {
        return hist;
    }

    public String report() {
        synchronized (hist) {
            return hist.getTotalCount() == 0 ? "arrival: no rows" : String.format(
                    "arrival from QuestDB (ms): p50=%.2f p90=%.2f p99=%.2f p99.9=%.2f max=%.2f",
                    hist.getValueAtPercentile(50) / 1e6, hist.getValueAtPercentile(90) / 1e6,
                    hist.getValueAtPercentile(99) / 1e6, hist.getValueAtPercentile(99.9) / 1e6,
                    hist.getMaxValue() / 1e6);
        }
    }

    public void reset() {
        synchronized (hist) {
            hist.reset();
        }
    }
}
