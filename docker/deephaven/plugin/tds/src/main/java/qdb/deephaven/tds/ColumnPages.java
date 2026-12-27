package qdb.deephaven.tds;

import java.util.BitSet;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;

/**
 * Page cache per column (option {@code column_fetch}; pure JDK, unit tested by tds/test.sh). A miss loads the
 * requested column, plus the columns that were read together with it on the page visited before: a scan over k
 * columns costs k queries for its first page and one for each later page. A load covers one column set, readers of
 * those columns wait for it, and nobody loads the same column of a page twice at the same time.
 *
 * <p>A load that throws {@link MissingColumnsException} is repeated with every column; after a tie (two rows with
 * one timestamp) the table always reads every column, because ties are ordered by the other columns.
 * Each entry holds one column of one page, so {@code cap = pages x columns} entries hold at most what
 * {@code pages} pages of whole rows hold.
 */
final class ColumnPages {
    interface Loader {
        /** the page with (at least) the columns {@code cols} */
        Page load(BitSet cols) throws Exception;
    }

    interface Projection {
        /** the page reduced to one column, so an entry does not keep the others in memory */
        Page only(Page page, int col);
    }

    private record K(long first, int n, int col) {
    }

    private final int columns;
    private final Projection projection;
    private final Map<K, CompletableFuture<Page>> map;
    private BitSet visit = new BitSet(), before = new BitSet(); // columns read on the current / previous page
    private long visitFirst = Long.MIN_VALUE;
    private boolean ties;

    ColumnPages(int columns, int cap, Projection projection) {
        this.columns = columns;
        this.projection = projection;
        this.map = new LinkedHashMap<>(16, 0.75f, true) {
            private static final long serialVersionUID = 1L;

            @Override
            protected boolean removeEldestEntry(Map.Entry<K, CompletableFuture<Page>> e) {
                return size() > cap;
            }
        };
    }

    Page get(long first, int n, int col, Loader loader) throws Exception {
        CompletableFuture<Page> f;
        BitSet want = null;
        CompletableFuture<Page>[] mine = null;
        synchronized (this) {
            if (first != visitFirst) {
                visitFirst = first;
                before = visit;
                visit = new BitSet();
            }
            visit.set(col);
            f = map.get(new K(first, n, col));
            if (f == null) {
                want = ties ? all() : before.get(col) ? (BitSet) before.clone() : new BitSet();
                want.set(col);
                mine = newFutures();
                for (int c = want.nextSetBit(0); c >= 0; c = want.nextSetBit(c + 1)) {
                    K k = new K(first, n, c);
                    if (map.containsKey(k)) {
                        want.clear(c);
                    } else {
                        mine[c] = new CompletableFuture<>();
                        map.put(k, mine[c]);
                    }
                }
                f = mine[col];
            }
        }
        if (mine != null) {
            load(first, n, want, mine, loader);
        }
        try {
            return f.get();
        } catch (ExecutionException e) {
            if (e.getCause() instanceof Exception x) {
                throw x;
            }
            throw e;
        }
    }

    /** loads {@code want} and completes {@code mine}, all of them, whatever happens */
    private void load(long first, int n, BitSet want, CompletableFuture<Page>[] mine, Loader loader) {
        try {
            Page p;
            try {
                p = loader.load(want);
            } catch (MissingColumnsException e) {
                BitSet every = all();
                synchronized (this) {
                    ties |= e.tie;
                    for (int c = 0; c < columns; c++) { // the other columns come for free: keep them too
                        K k = new K(first, n, c);
                        if (mine[c] == null && !map.containsKey(k)) {
                            mine[c] = new CompletableFuture<>();
                            map.put(k, mine[c]);
                        }
                    }
                }
                p = loader.load(every);
            }
            boolean history = p.pieces().stream().anyMatch(Piece::fromHistory);
            for (int c = 0; c < columns; c++) {
                if (mine[c] != null) {
                    mine[c].complete(history ? projection.only(p, c) : p);
                }
            }
            if (!history) { // served from RAM: caching it would only hold hot rows
                forget(first, n, mine);
            }
        } catch (Throwable t) {
            forget(first, n, mine);
            for (CompletableFuture<Page> x : mine) {
                if (x != null) {
                    x.completeExceptionally(t);
                }
            }
        }
    }

    private synchronized void forget(long first, int n, CompletableFuture<Page>[] mine) {
        for (int c = 0; c < columns; c++) {
            if (mine[c] != null) {
                map.remove(new K(first, n, c), mine[c]);
            }
        }
    }

    private BitSet all() {
        BitSet b = new BitSet(columns);
        b.set(0, columns);
        return b;
    }

    @SuppressWarnings({"unchecked", "rawtypes"})
    private CompletableFuture<Page>[] newFutures() {
        return new CompletableFuture[columns];
    }

    synchronized boolean ties() {
        return ties;
    }

    synchronized int entries() {
        return map.size();
    }
}
