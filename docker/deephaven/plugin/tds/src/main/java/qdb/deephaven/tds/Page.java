package qdb.deephaven.tds;

import java.util.List;

/**
 * Result of {@link LiveIndex#execute}: consecutive pieces covering the requested positions. {@code extra} /
 * {@code missing}: rows above / below the frozen counts of the segments read; {@code unattributed}: the part of
 * {@code extra} that no known exclusion or unresolved upsert key could explain (trimmed from the end of its
 * segment, see {@link LiveIndex#assemble}).
 */
public record Page(List<Piece> pieces, long rows, long extra, long missing, long unattributed) {
    public static final Page EMPTY = new Page(List.of(), 0, 0, 0, 0);

    public Page(List<Piece> pieces, long rows, long extra, long missing) {
        this(pieces, rows, extra, missing, extra);
    }
}
