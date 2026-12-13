package qdb.deephaven.tds;

import java.io.IOException;
import java.util.function.LongSupplier;

/**
 * The read protocol that keeps cold re-reads exact while QuestDB commits concurrently.
 *
 * <p>Race: QuestDB applies a late row (committed, visible to a range query) before the push stream delivers it.
 * Until the push is processed the index has no exclusion for it, so a re-read of its RANGE returns it among the
 * frozen rows, displacing one (positions inside that segment shift, the last row falls off).
 *
 * <p>Protocol (no retry, no livelock under continuous commits): plan, fetch, then read the applied transaction A
 * (every row the fetch saw has txn &lt;= A), wait until the stream delivered A ({@code index.maxSeq() >= A}),
 * take a second plan and fit the rows already fetched with ITS exclusions (rows between the fetch and A that
 * are not in the fetched batch are harmless: excluding an absent key does nothing). If the stream stalls for
 * {@code waitNanos} the page is fitted with what is known and any displaced row shows up in {@code extra}.
 * Pages served from RAM only never wait.
 */
public final class PageReader {
    private PageReader() {}

    /**
     * @param lock the monitor that guards the index (also held by the stream thread around push / fold)
     * @param applied QuestDB's applied (visible) WAL transaction, cheap to call
     */
    public static Page read(
            Object lock, LiveIndex index, long offset, int n, RangeFetcher fetcher, RowOrder order,
            LongSupplier applied, long waitNanos) throws IOException, InterruptedException {
        LiveIndex.Plan plan;
        synchronized (lock) {
            plan = index.plan(offset, n);
        }
        RowBatch fetched = LiveIndex.fetch(plan, fetcher, order);
        Page page;
        if (fetched == null) {
            page = LiveIndex.assemble(plan, null, order);
        } else {
            long target = applied.getAsLong();
            long deadline = System.nanoTime() + waitNanos;
            LiveIndex.Plan newer;
            while (true) {
                synchronized (lock) {
                    newer = index.plan(offset, n);
                    if (index.maxSeq() >= target || System.nanoTime() >= deadline) break;
                }
                Thread.sleep(0, 200_000);
            }
            page = LiveIndex.assemble(LiveIndex.withExclusionsOf(plan, newer), fetched, order);
        }
        synchronized (lock) {
            index.recordRead(page);
        }
        return page;
    }
}
