# Roadmap

Planned and in-flight work, as of 2026-12-13. Items move to [Current stack](CURRENT_STATUS.md) (and the
topic guides) once they are merged to `master` and verified.

## Done, waiting for `master`

These are merged on the local integration branches `integration/all` and `integration/final` (the branches below are ancestors of
it) but not yet on `master`:

- **Java TableDataService** (`java-tds/spike`, `java-tds/spike-ci`, `java-tds/core*`, `java-tds/phase1`,
  `java-tds/phase1-fixes`): `qdb_live.tds_table` over `qdb-deephaven-tds.jar`, driven by the pub/sub push
  stream instead of polling. Design and status: [plans/java-tds.md](plans/java-tds.md).
- **Deephaven plugin split into jars** (`common`, `push`, `tds`).
- **Pub/sub `PROGRESS` marker** (`questdb-plugin/progress`) and **`HISTOGRAM ... WHERE`**
  (`questdb-plugin/histogram-where`, `-fixes`), plus plugin hardening (`questdb-plugin/hardening*`).
- **One shared ingest writer for all four stamped tables** (`ingest/trades-writer`, `-hardkill`,
  `ingest/writer-review-fixes`), **adaptive client flush** (`ingest/adaptive-flush`), the books switch
  (`ingest/orderbooks-switch`, `INGEST_ORDERBOOKS`).
- **Shared writer is the only ingest mode** (`cleanup/shared-writer-only`): `per_worker` and `QUESTDB_SERVER_TS` retired, modules renamed (`shared_writer.py`, `writer_channel.py`, `WriterClient`, `WRITER_*` variables).
- **Java TDS as the default live table** (`cleanup/java-tds-default`, merged with the shared-writer change on the local `integration/final`): made the Java TDS the default live table and removed the Python TableDataService
  (`qdb_backend`, `qdb_prefix`, `qdb_pagecache`), the hybrid path (`qdb_hybrid*`) and the Postgres-wire path
  (ConnectorX, SQLAlchemy, psycopg2); static reads are QWP only. `orderbooks_live_via_questdb_wal.py` became
  `orderbooks_live.py`; the two Python-TDS examples became `examples/trades_live_paged_history.py`. The retired code is at
  commit `fbe544c` ([history](history/README.md)).
- Portal security fixes (`portal/security`), health-check and CPU-limit work (`ops/health-switch-cpu-limits*`),
  bounded notebook state (`notebooks/bounded-state`), `cleanup/*` branches, `cleanup/audit3-code`.

## In progress

- **QuestDB 10.3.0 upgrade** (`upgrade/questdb-10.3.0-v2`, phase A done: code, patch rebase, client 1.3.13;
  phase B: image build, merge-append on/off and partition-size measurements on a disposable stack, e2e gate).

## Planned

- **Live checks of the Java TDS**: exactness and latency on a disposable stack (`docker/deephaven/plugin/test/tds/`),
  the PROGRESS marker against the real plugin, then the notebooks use it everywhere.
- **Split the QuestDB plugin into separate jars by function**: `questdb-pubsub.jar` today bundles pub/sub
  (`qdb.pubsub`), access control (`qdb.acl`) and the cold tier (`qdb.tier`). It is started in place of QuestDB's
  `ServerMain` (`docker/questdb/Dockerfile` CMD), so the split must keep the startup class and the module layout
  working.
- **Deephaven 43.2** once `ghcr.io/deephaven/server-ui:43.2` is published (the 43.2 source release is out; it
  brings web-client-ui 1.36).
