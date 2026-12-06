package qdb.pubsub;

import io.questdb.cairo.CairoEngine;
import io.questdb.cairo.TableReader;
import io.questdb.cairo.TableToken;
import io.questdb.griffin.SqlExecutionContextImpl;

import java.util.ArrayList;
import java.util.List;

/**
 * An execution context that remembers the table readers a query's cursor acquires. A reader is
 * loaded when it is taken from the pool and stays on that transaction until it is returned, so the
 * {@link TableReader#getSeqTxn()} of the readers acquired by {@code factory.getCursor(...)} is
 * exactly the table state the cursor scans: the pub/sub snapshot uses it to start the live tail
 * right after the snapshot (QuestDB's own reader-pool supervisor hook cannot be used: the query
 * progress wrapper replaces it while the cursor is opened). Single threaded, like the hub.
 */
final class PinningContext extends SqlExecutionContextImpl {
    private final List<TableReader> taken = new ArrayList<>(2);
    private String dir;

    PinningContext(CairoEngine engine, int sharedQueryWorkerCount) {
        super(engine, sharedQueryWorkerCount);
    }

    /** start remembering readers of the table in directory {@code dirName} */
    void track(String dirName) {
        taken.clear();
        dir = dirName;
    }

    /** stop remembering; the seqTxn all remembered readers are on, or -1 when none or they differ */
    long untrack() {
        dir = null;
        long t = -1;
        for (int i = 0, n = taken.size(); i < n; i++) {
            long x = taken.get(i).getSeqTxn();
            if (t != -1 && x != t) {
                t = -1;
                break;
            }
            t = x;
        }
        taken.clear();
        return t;
    }

    @Override
    public TableReader getReader(TableToken tableToken, long version) {
        TableReader r = super.getReader(tableToken, version);
        remember(tableToken, r);
        return r;
    }

    @Override
    public TableReader getReader(TableToken tableToken) {
        TableReader r = super.getReader(tableToken);
        remember(tableToken, r);
        return r;
    }

    private void remember(TableToken tableToken, TableReader r) {
        if (dir != null && dir.equals(tableToken.getDirName())) {
            taken.add(r);
        }
    }
}
