# Documentation

Start with the [project README](../README.md) for installation and the shared
notebooks. [Current stack](CURRENT_STATUS.md) describes the implemented
architecture, data model, operating modes, persistence and validation limits.

| Topic | Guide |
|---|---|
| Current services and local review deployment | [Architecture and operations](CURRENT_STATUS.md) |
| Planned and in-flight work | [Roadmap](ROADMAP.md) |
| Compose limits, Makefile, backup / restore, CI, health check, upgrade runbook | [Operations](operations.md) |
| Every measured number, with its date | [Performance](performance.md) |
| Notebooks, Python libraries, dashboards, Java TDS in notebooks | [Notebooks](notebooks.md) |
| Perps, liquidity metrics, top of book, venue quirks | [Perps](perps.md) |
| Venues, symbols, workers, conflation, synthetic feeds | [Ingestion](../docker/cryptofeed/INGEST.md) |
| SSO, users, ACL configuration, apps, Claude/MCP | [Portal](../docker/portal/README.md) |
| Applied-WAL push protocol and access control | [QuestDB plugin](../docker/questdb/plugin/README.md) |
| Java push into Deephaven | [Deephaven plugin](../docker/deephaven/plugin/README.md) |
| Partition conversion and retention stages | [Storage policies](../docker/questdb/STORAGE_POLICY.md) |
| Object-store tier, recovery and node coordination | [Cold storage](../docker/questdb/COLD_STORAGE.md) |
| Order-book arrays and retention | [Orderbooks](orderbooks.md) |
| Runnable shared scripts, helpers and examples | [Notebook directory guide](../data/deephaven/notebooks/README.txt) |
| Test suite index, commands, layout and troubleshooting | [Tests index](../docker/cryptofeed/tests/README.md) |

Use the appropriate Compose project's `ps` and `logs` for current health. The
[history](history/README.md) directory lists retired reports and code (with the commits to `git show`);
their versions, paths and performance figures may no longer apply.
