# Roadmap

Open work only. Finished work is described in the guides ([index](README.md)); git has the rest.

## Planned

- **Split the QuestDB plugin into jars by function**: `questdb-pubsub.jar` bundles pub/sub (`qdb.pubsub`), access
  control (`qdb.acl`) and the cold tier (`qdb.tier`). It is started in place of QuestDB's `ServerMain`
  (`docker/questdb/Dockerfile` CMD), so a split must keep the startup class and the module layout working.
- **Java TDS: one location per QuestDB partition.** Today a TDS table is one append-only location, so rows that
  QuestDB's TTL drops after they were published stay in the table as null rows (`missing_rows`). A clean head needs
  a location per partition (`TableUpdateMode.ADD_REMOVE`), removed when the partition is dropped. Current behaviour
  is pinned by `docker/deephaven/plugin/test/tds/ttl_drop.py`.
- **Deephaven 43.2** once `ghcr.io/deephaven/server-ui:43.2` is published.

## Known gaps

- Push resume is by timestamp (`SINCE`), not by transaction: rows arriving later than the resume overlap are not
  recovered ([QuestDB plugin, Limits](../docker/questdb/plugin/README.md#limits)).
- A principal with any insert grant can make ingestion auto-create an empty table of any name (same section).
- A snapshot runs on the single pub/sub thread: a very large one delays other subscribers for the length of its scan.
- Ingest: the end-to-end latency and CPU of the Rust service have not been measured against the previous ingest
  (`docker/e2e/latency_run.sh`, [docker/e2e](../docker/e2e/README.md)).
- Portal: app-key rotation, runtime revocation and an external Claude / MCP session have unit coverage only; an
  established data stream outlives browser logout.
- Live venue data is checked by the health check per venue and table, not per instrument.
