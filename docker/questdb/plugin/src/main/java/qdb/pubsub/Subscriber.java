package qdb.pubsub;

import io.questdb.cairo.sql.Record;

/** What a {@link TableHub} delivers rows to. */
interface Subscriber {
    /** Rows of transactions at or below this are not delivered (covered by the subscriber's snapshot). */
    long startSeqTxn();

    /** @param row published-schema record (table columns + qdb_op + qdb_seq_txn) */
    void onRow(Record row);

    /** False once the subscriber ended its stream (e.g. over the pending-row limit): a snapshot scan stops feeding it. */
    default boolean accepting() {
        return true;
    }

    /** The hub cannot continue this stream; the subscriber must end it with this message. */
    void onFailure(byte status, String message);
}
