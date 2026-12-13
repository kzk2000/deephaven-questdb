# Documentation

Start with the [project README](../README.md) for installation and the shared
notebooks. [Current stack](CURRENT_STATUS.md) describes the implemented
architecture, data model, operating modes, persistence and validation limits.

| Topic | Guide |
|---|---|
| Current services and local review deployment | [Architecture and operations](CURRENT_STATUS.md) |
| Planned and in-flight work | [Roadmap](ROADMAP.md) |
| Venues, symbols, workers, conflation, synthetic feeds | [Ingestion](../docker/cryptofeed/INGEST.md) |
| SSO, users, ACL configuration, apps, Claude/MCP | [Portal](../docker/portal/README.md) |
| Applied-WAL push protocol and access control | [QuestDB plugin](../docker/questdb/plugin/README.md) |
| Java push into Deephaven | [Deephaven plugin](../docker/deephaven/plugin/README.md) |
| Partition conversion and retention stages | [Storage policies](../docker/questdb/STORAGE_POLICY.md) |
| Object-store tier, recovery and node coordination | [Cold storage](../docker/questdb/COLD_STORAGE.md) |
| Order-book arrays and retention | [Orderbooks](orderbooks.md) |
| Runnable shared scripts, helpers and examples | [Notebook directory guide](../data/deephaven/notebooks/README.txt) |
| Test suite index, commands and layout | [Tests index](../docker/cryptofeed/tests/README.md), [TESTING.md](../docker/cryptofeed/tests/TESTING.md) |
| October 26 fixes, tests and remaining gaps | [Review report](review-2026-10-26/report.txt) |
| Shared-script reorganization and smoke checks | [Consolidation](review-2026-10-26/consolidation.txt) |

The [review directory](review-2026-10-26/) holds the October 26 report (raw test logs removed), not a
live health monitor. Use the appropriate Compose project's `ps` and `logs` for
current health. The [history](history/README.md) directory preserves older designs
and results; its versions, paths and performance figures may no longer apply.
