package qdb.deephaven.tds;

import java.io.IOException;

/**
 * Resolves a late UPSERT (qdb_op 2) whose RANGE is no longer in RAM. The stream does not say whether the key
 * was new or replaced an existing row, and only a new key adds a row to a re-read of the RANGE.
 *
 * <p>{@link #isNew} must answer: was this key NOT stored in the table within [lo, hi) before transaction
 * {@code seqTxn} was applied? (true = the upsert added a row the frozen count does not contain, so the index
 * excludes it on re-reads like a late insert; false = it replaced a counted row.) Asking QuestDB "does the key
 * exist now" is not enough: after the upsert it always does. The integration has to answer it from state older
 * than the transaction (for example the history it counted at, or a probe of the key made before the commit
 * applied); until it does, the key stays unresolved and {@link LiveIndex#assemble} attributes extra rows to
 * unresolved keys first. Called off the index lock, may block on I/O.
 */
@FunctionalInterface
public interface KeyProbe {
    boolean isNew(long lo, long hi, Object key, long seqTxn) throws IOException;
}
