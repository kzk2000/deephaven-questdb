# Deephaven + QuestDB

A crypto market-data stack with persistent storage in QuestDB, live analytics in
Deephaven, and an optional single-sign-on portal with a separate server per user.
It includes spot and perpetual-futures ingestion, dashboards, published apps,
Claude/MCP integration, and optional cold storage.

The repository builds **QuestDB 10.2.0** and **Deephaven server-ui 42.7** with its
own Java plugins. QuestDB also receives the repository's storage-policy source
patch. These are custom builds, not unmodified upstream images.

## Data flow

```mermaid
flowchart LR
    E[Exchange WebSockets] --> C[Cryptofeed workers]
    C -->|QWP / HTTP :9000| Q[QuestDB WAL tables and views]
    Q -->|Push subscriptions :9010| D[Deephaven]
    Q -->|QWP queries :9000 / PG :8812| D
    D --> B[Tables, charts and dashboards]
    Q -. optional tier agent .-> S[S3-compatible cold storage]
    U[Browser] --> T[Traefik + OIDC]
    T --> P[Portal]
    P -->|Docker API| D
```

- **Ingestion:** cryptofeed 3.0.1, sharded workers, trade deduplication, top-of-book
  quotes, conflated order books, and perps depth/slippage metrics. Configure venues,
  symbols and channels in [feeds.yaml](docker/cryptofeed/feeds.yaml). The checked-in
  configuration uses a **100 ms** flush interval and retains unacknowledged writes
  in a persistent client spool.
- **Storage:** WAL tables and materialized views. The `qdb.pubsub` plugin tails
  applied WAL transactions; `qdb.acl` enforces optional table/view/column grants.
- **Analytics:** Java push for recent live rows; Python push and hybrid/paged
  backends for other workloads; polling state tables for dashboards over views.
- **Portal:** Traefik, oauth2-proxy, Keycloak and PostgreSQL provide sign-in and
  routing. The portal creates personal Deephaven containers, manages notebooks,
  and optionally runs published apps and Claude tools.
- **Cold storage:** the patched storage-policy scheduler and `qdb.tier` can convert
  partitions to Parquet and move them into an S3-compatible bucket.

See [stack architecture and operations](docs/CURRENT_STATUS.md) for the services,
ports, persistence, read paths, and validation boundaries.

## Start a base stack

Requires Docker Engine with Compose v2 supporting `!override`, Make, and enough
memory for the configured heaps. The base Deephaven heap is 12 GiB; adjust
`START_OPTS` for a smaller machine. Python and `uv` are used by setup/test commands.

```bash
git clone https://github.com/kzk2000/deephaven-questdb.git
cd deephaven-questdb
make build
make up
make ps
make test
```

Open **http://localhost:10000** for Deephaven and **http://localhost:9000** for
QuestDB. The base stack uses anonymous Deephaven access and publishes database
ports on the host; it is intended for a trusted development environment.

Run the main dashboard in the Deephaven console:

```python
exec(open('/data/storage/notebooks/perps_dashboard.py').read())
```

The resulting widget is named `perps_dashboard`. Startup includes database and
Java/Python initialization; use service logs and health status rather than a fixed
30-second wait.

## Start the portal / personal servers

For a new tenant installation:

```bash
docker/portal/setup.sh                  # writes .env secrets, builds, starts, creates first admin
docker/portal/sso-user.sh add alice quant
```

Open **http://dh.localhost:8000/**, sign in, and select **Open Deephaven**. Personal
servers use `http://<user>.dh.localhost:8000/ide/`. There is no universal default
portal password: setup/user creation establishes the credentials.

The tenant configuration enables QuestDB ACLs, disables anonymous TCP ILP, and
binds database endpoints to localhost. `qdb-*` identity-provider groups map to
[ACL grants](docker/portal/conf/acl.conf). The shared anonymous Deephaven service is not
started in tenant mode unless the `shared-dh` profile is enabled.

```bash
make tenants-up
make tenants-down               # same checkout-scoped shutdown as make down; keeps volumes
```

See the [portal guide](docker/portal/README.md) for OIDC, users, TLS, app publishing,
Claude chat and MCP. **For the already-running review installation on this
machine**, use the separate project commands in
[Current local deployment](docs/CURRENT_STATUS.md#current-local-deployment);
ordinary `make up` targets a different Compose deployment.

## Shared notebooks

In a personal server, open `notebooks/shared/` in the File Explorer. In the base
stack, these files are directly under `notebooks/`.

| Main script | Purpose |
|---|---|
| `perps_dashboard.py` | Perps liquidity, prices, basis, volume and flow |
| `ingest_dashboard.py` | Worker health and ingestion metrics |
| `trades_live_java.py` | Recent live trades from the Java push client |
| `orderbooks_live_via_questdb_wal.py` | Live paged order books |
| `trades_chart_live.py` | Interactive TradingView candles and tick charts |

`examples/` holds six static/alternative demos. `lib/` holds fourteen support
modules; imports remain unchanged. Shared files are read-only in personal servers;
save your own notebooks outside `shared/`.

```python
# Personal server: run a shared dashboard.
exec(open('/data/storage/notebooks/shared/perps_dashboard.py').read())

# Static query and bounded live subscription, in either deployment.
import qdb
snapshot = qdb.get_trades(last_nticks=1000)
from qdb_java import push_table
quotes = push_table('quotes', symbols=['BTC-USD'], capacity=200_000)
```

## Operations and tests

| Command | Purpose |
|---|---|
| `make build`, `make up` | Build and start the default base deployment |
| `make down`, `make tenants-down` | Stop all Compose projects from this checkout, including personal/app containers; retain data |
| `make ps`, `make logs`, `make test` | Base status, logs and health/data checks |
| `make pytest` | Pinned Python suite; some tests need a running QuestDB |
| `python3 docker/portal/test/test_claude.py` | Portal tools, OAuth, app and MCP unit tests |
| `make cold-up`, `make cold-down` | Base stack with the optional cold-storage overlay |

For a routine image update, use `make build && make up`. **`make rebuild` runs
`docker compose down -v`**, removing named volumes, including the ingest spool.
`make build_with_drop` drops market-data tables/views. These are not routine restart
commands. A plain `down` retains volumes and bind-mounted data. `make down` discovers the
original project names, overlays and environment files from Docker labels, so it
also stops custom review deployments. Preview it with
`python3 -B scripts/stack_down.py --dry-run`. Other checkouts are excluded.
`make up` still starts the default base deployment; use the original Compose
project/override arguments to restart a custom deployment.

## Verification and documentation

The October 26 review validated image builds, live read paths, dashboards, SSO,
ACL/data-loss regressions, and cold-storage recovery/stress tests. After script
consolidation, the host suite passed **213 tests with 5 skips**, and a fresh
Deephaven server passed the runtime smoke checks. Snapshot/reconnect races and
parts of app/MCP runtime behavior remain outside that assurance; this is not a
blanket production-readiness claim.

- [Documentation index](docs/README.md)
- [Architecture, deployment and current validation](docs/CURRENT_STATUS.md)
- [Ingestion and scaling](docker/cryptofeed/INGEST.md)
- [Portal, published apps and Claude/MCP](docker/portal/README.md)
- [QuestDB pubsub / ACL plugin](docker/questdb/plugin/README.md)
- [Deephaven Java plugin](docker/deephaven/plugin/README.md)
- [Storage policies](docker/questdb/STORAGE_POLICY.md) and [cold storage](docker/questdb/COLD_STORAGE.md)
- [Review evidence and outstanding work](docs/review-2026-10-26/report.txt)
- [Shared-script validation](docs/review-2026-10-26/consolidation.txt)
- [Historical records](docs/history/README.md)
