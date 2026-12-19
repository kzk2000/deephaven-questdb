# Roadmap

Planned and in-flight work, as of 2026-12-19. Items move to [Current stack](CURRENT_STATUS.md) (and the
topic guides) once they are merged to `master` and verified.

## Done (merged to `master`)

Merged and live; details in [Current stack](CURRENT_STATUS.md) and the topic guides:

- **Java TableDataService** (`qdb_live.tds_table` over `qdb-deephaven-tds.jar`, driven by the pub/sub push stream
  instead of polling) as the default live table; the Python TDS, hybrid and Postgres-wire paths are retired
  (code at commit `fbe544c`, [history](history/README.md)). Design and status: [plans/java-tds.md](plans/java-tds.md).
- **Deephaven plugin split into jars** (`common`, `push`, `tds`); **pub/sub `PROGRESS` marker**, **`HISTOGRAM ... WHERE`**
  and plugin hardening.
- **One shared ingest writer for all four stamped tables**, adaptive client flush, the books switch
  (`INGEST_ORDERBOOKS`); `per_worker` and `QUESTDB_SERVER_TS` retired.
- **QuestDB 10.3.0** (source build + storage-policy patch, `orderbooks` PARTITION BY 5 MINUTES, merge-append off),
  deployed live 2026-12-14.
- Portal security fixes, health-check and CPU-limit work, bounded notebook state, cleanup branches.
- 2026-12-19 audit fixes (ingest side): ports bound to this machine by default (`BIND_ADDRESS`), integration tests
  refuse the live ports, cryptofeed attribution notice.

## Planned

- **Live checks of the Java TDS**: exactness and latency on a disposable stack (`docker/deephaven/plugin/test/tds/`),
  the PROGRESS marker against the real plugin, then the notebooks use it everywhere.
- **Split the QuestDB plugin into separate jars by function**: `questdb-pubsub.jar` today bundles pub/sub
  (`qdb.pubsub`), access control (`qdb.acl`) and the cold tier (`qdb.tier`). It is started in place of QuestDB's
  `ServerMain` (`docker/questdb/Dockerfile` CMD), so the split must keep the startup class and the module layout
  working.
- **Deephaven 43.2** once `ghcr.io/deephaven/server-ui:43.2` is published (the 43.2 source release is out; it
  brings web-client-ui 1.36).
