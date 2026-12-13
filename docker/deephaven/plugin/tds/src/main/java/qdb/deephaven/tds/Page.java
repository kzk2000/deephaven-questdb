package qdb.deephaven.tds;

import java.util.List;

/** Result of {@link LiveIndex#execute}: consecutive pieces covering the requested positions. */
public record Page(List<Piece> pieces, long rows, long extra, long missing) {
    public static final Page EMPTY = new Page(List.of(), 0, 0, 0);
}
