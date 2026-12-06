package qdb.tier;

/** Where the tier components report what they did: the server log and, when enabled, {@code tier_log}. */
interface EventSink {
    void event(String table, String part, String action, String detail);
}
