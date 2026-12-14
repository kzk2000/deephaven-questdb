package qdb.deephaven.common;

import it.unimi.dsi.fastutil.longs.Long2IntOpenHashMap;

import java.util.ArrayDeque;

/**
 * Exact resume after a reconnect: remembers the hashes of the rows delivered within the resume
 * overlap of the newest timestamp, so the re-sent snapshot ({@code SINCE max(ts) - overlap}) can be
 * filtered. Not thread safe: the subscription synchronizes on this object, because the stream
 * thread both fills it and (between connections) arms it.
 */
public final class ResumeDedup {
    private final long overlapMicros;
    private long ticksPerMicro = 1; // 1 for TIMESTAMP (us), 1000 for TIMESTAMP_NS
    private long maxTs = Long.MIN_VALUE; // raw wire ticks
    private final ArrayDeque<long[]> recent = new ArrayDeque<>(); // {ts, hash}
    private final Long2IntOpenHashMap recentCount = new Long2IntOpenHashMap();
    private boolean active;

    public ResumeDedup(long overlapMicros) {
        this.overlapMicros = overlapMicros;
    }

    public void setTicksPerMicro(long ticksPerMicro) {
        this.ticksPerMicro = ticksPerMicro;
    }

    public long ticksPerMicro() {
        return ticksPerMicro;
    }

    /** forgets everything delivered (the table was recreated): the next resume starts from the initial query */
    public void reset() {
        maxTs = Long.MIN_VALUE;
        recent.clear();
        recentCount.clear();
        active = false;
    }

    /** true while the re-sent snapshot of a resume is being filtered */
    public boolean active() {
        return active;
    }

    /** the re-sent snapshot is over */
    public void finish() {
        active = false;
    }

    /** true if a row with this hash was delivered inside the overlap window */
    public boolean seen(long hash) {
        return recentCount.get(hash) > 0;
    }

    /**
     * Arms the filter for a resubscribe. Returns the {@code SINCE} tick to resume from, or
     * {@link Long#MIN_VALUE} when nothing was delivered yet (resubscribe from the initial query).
     */
    public long beginResume() {
        if (maxTs == Long.MIN_VALUE) {
            return Long.MIN_VALUE;
        }
        active = true;
        return maxTs - overlapMicros * ticksPerMicro;
    }

    /** Advances the newest timestamp; true if this row falls in the window whose hashes are kept. */
    public boolean track(long ts) {
        if (ts > maxTs) {
            maxTs = ts;
        }
        return ts >= maxTs - window();
    }

    public void add(long ts, long hash) {
        recent.addLast(new long[]{ts, hash});
        recentCount.addTo(hash, 1);
    }

    /** drops hashes that fell out of the window (call once per batch) */
    public void expire() {
        final long limit = maxTs - window();
        while (!recent.isEmpty() && recent.peekFirst()[0] < limit) {
            long h = recent.pollFirst()[1];
            if (recentCount.addTo(h, -1) <= 1) {
                recentCount.remove(h);
            }
        }
    }

    private long window() {
        return 2 * overlapMicros * ticksPerMicro;
    }
}
