# Documentation

Start with the [project README](../README.md) (install, first run, notebooks), then
[architecture](architecture.md) (services, data model, modes, persistence).

| Topic | Guide |
|---|---|
| Services, tables, timestamps, base / tenant modes, persistence | [Architecture](architecture.md) |
| Compose settings, Makefile, backup / restore, CI, health check, upgrade runbook | [Operations](operations.md) |
| Notebooks, Python libraries, dashboards, which read path to use | [Notebooks](notebooks.md) |
| Order-book arrays, retention, period views | [Orderbooks](orderbooks.md) |
| Perps, liquidity metrics, top of book, venue quirks | [Perps](perps.md) |
| Ingest: feeds, workers, the shared writer, delivery guarantees, environment | [Ingestion](../docker/cryptofeed/INGEST.md) |
| Push protocol (`SUBSCRIBE`, `HISTOGRAM`, `PROGRESS`), access control | [QuestDB plugin](../docker/questdb/plugin/README.md) |
| Push tables and the Java TableDataService in Deephaven | [Deephaven plugin](../docker/deephaven/plugin/README.md) |
| Parquet conversion of old partitions | [Storage policies](../docker/questdb/STORAGE_POLICY.md) |
| Object-store tier, recovery, node coordination | [Cold storage](../docker/questdb/COLD_STORAGE.md) |
| SSO, users, grants, published apps, Claude / MCP | [Portal](../docker/portal/README.md) |
| Unit, integration and simulation tests | [Tests](../docker/cryptofeed/tests/README.md) |
| Disposable end-to-end stack | [docker/e2e](../docker/e2e/README.md) |
| Every measured number, with its date | [Performance](performance.md) |
| Open work and known gaps | [Roadmap](ROADMAP.md) |
| Retired code and reports, with the commits that hold them | [History](history/README.md) |
