package qdb.pubsub;

/** Lets a snapshot retry discard the rows it already buffered. */
interface SnapshotBuffer {
    void mark();

    void rollback();
}
