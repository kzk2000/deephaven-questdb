/**
 * Applied-mode, dedup-aware pub/sub for QuestDB, served over QuestDB's own
 * QWP egress wire protocol (WebSocket) so stock QuestDB clients can subscribe.
 * Built against QuestDB internals: pin it to the exact QuestDB version it was compiled for.
 */
module qdb.pubsub {
    requires io.questdb;
    requires jdk.unsupported;
}
