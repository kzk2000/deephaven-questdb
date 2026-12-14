# Roadmap

Planned and in-flight work. Items move to [Current stack](CURRENT_STATUS.md) (and CLAUDE.md)
once they are merged and verified.

## In progress

- **Java TableDataService for QuestDB** (branches `java-tds/core`, `java-tds/spike`): a native
  Deephaven TDS driven by the pub/sub push stream instead of polling. It is a Java port of the
  `qdb_hybrid_core` design: segment counts come from the stream, the tail is served from RAM,
  history pages come from QuestDB, and late rows are appended. It uses one location and settle 0
  by default. Goal: new rows visible in the Deephaven UI about as fast as today's push tables
  (~50-70 ms receipt -> browser, estimate), against ~0.5 s for the Python TDS.
- **Deephaven plugin split into separate jars**: `qdb-deephaven-common.jar` (shared stream
  client, token, column decoding), `qdb-deephaven-push.jar` (`QuestDb.blink/ring/appendOnly`),
  `qdb-deephaven-tds.jar` (the Java TDS).
- **QuestDB 10.3.0 upgrade** (branch `upgrade/questdb-10.3.0`) and QuestDB Java client 1.3.13.
- **Adaptive client flush** (branch `ingest/adaptive-flush`): the first row after a quiet gap
  is sent at once; under load there is still at most one flush per `QUESTDB_AUTO_FLUSH_MS`.

## Planned

- **Split the QuestDB plugin into separate jars by function**: `questdb-pubsub.jar` today
  bundles pub/sub (`qdb.pubsub`), access control (`qdb.acl`) and the cold tier (`qdb.tier`).
  It is started in place of QuestDB's `ServerMain` (`docker/questdb/Dockerfile` CMD), so the
  split must keep the startup class and the module layout working.
- **Pub/sub `PROGRESS` marker** (implemented on `questdb-plugin/progress`, see the plugin README; client changes outstanding): an opt-in synthetic row per transaction that yields no rows,
  and one per idle interval. It lets the Java TDS catch up without timeouts and keeps the stall
  watchdog safe on quiet tables. To be built on top of the QuestDB 10.3.0 branch.
- **Deephaven 43.2** once `ghcr.io/deephaven/server-ui:43.2` is published (the 43.2 source
  release is out; it brings web-client-ui 1.36).
