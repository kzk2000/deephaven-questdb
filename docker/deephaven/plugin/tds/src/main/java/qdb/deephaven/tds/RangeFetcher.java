package qdb.deephaven.tds;

import java.io.IOException;

/**
 * Reads rows lo <= ts < hi from QuestDB (one query), ordered by {@link TotalOrder#orderBy} (ties on array
 * columns may be left unresolved: the index re-sorts a batch that is not in order).
 */
@FunctionalInterface
public interface RangeFetcher {
    RowBatch fetch(long lo, long hi) throws IOException;
}
