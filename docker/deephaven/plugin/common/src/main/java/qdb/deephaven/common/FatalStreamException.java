package qdb.deephaven.common;

/**
 * Thrown by a {@code PushStream.Handler.onBatch} for a problem no retry can fix (a column of the table
 * was dropped or retyped): the stream stops, logs one ERROR, calls {@code Handler.onFatal} and closes,
 * instead of resubscribing forever. Pure JDK (unit tested by tds/test.sh).
 */
public final class FatalStreamException extends IllegalStateException {
    public FatalStreamException(String message) {
        super(message);
    }
}
