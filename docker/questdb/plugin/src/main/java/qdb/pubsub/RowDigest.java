package qdb.pubsub;

import io.questdb.cairo.sql.Record;
import io.questdb.cairo.sql.RecordMetadata;

/**
 * Value hash of whole rows, for comparing table contents across nodes (cold storage verifies a
 * partition read from object storage against the leader's digest with it). Symbols hash by value,
 * not by key, so two nodes with different symbol tables agree only when the rows truly match.
 */
public final class RowDigest {
    private final TableSchema schema;
    private final RowHasher hasher = new RowHasher();

    private RowDigest(TableSchema schema) {
        this.schema = schema;
    }

    /** @param m the table's metadata (reader or {@code SELECT *}) */
    public static RowDigest of(RecordMetadata m) {
        return new RowDigest(TableSchema.of(m));
    }

    /** the column list to SELECT so records line up with {@link #hash} */
    public String selectList() {
        return schema.selectList();
    }

    public String timestampColumn() {
        return schema.tsColumn();
    }

    /** a 64-bit hash of every column of the record (selected with {@link #selectList()}) */
    public long hash(Record r) {
        hasher.hash(r, schema);
        return hasher.valueHash;
    }

    /** the running digest after one more row (order-sensitive) */
    public static long next(long acc, long rowHash) {
        return acc * 0x9E3779B97F4A7C15L + RowHasher.fmix(rowHash);
    }
}
