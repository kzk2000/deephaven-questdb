# Deephaven + QuestDB

A crypto market-data stack with persistent storage in QuestDB, live analytics in
Deephaven, and an optional single-sign-on portal with a separate server per user.
It includes spot and perpetual-futures ingestion, dashboards, published apps,
Claude/MCP integration, and optional cold storage.

The repository builds **QuestDB 10.3.0** and **Deephaven server-ui 43.1** with its
own Java plugins. QuestDB also receives the repository's storage-policy source
patch. These are custom builds, not unmodified upstream images.

![Cross-exchange arbitrage dashboard ticking live](docs/img/crossarb_dashboard.gif)

*Cross-exchange arbitrage on linear perps (Deribit, OKX, Binance, Bybit, Hyperliquid; BTC/ETH/SOL), pushed from QuestDB into Deephaven in real time.*
[Full-size screenshot](docs/img/crossarb_dashboard.png). To open it, run `make up`, then open
<http://localhost:10000/iframe/widget/?name=crossarb_dashboard>.

## Data flow

```mermaid
flowchart LR
    E[Exchange WebSockets] --> C[Ingest service, Rust]
    C -->|QWP / HTTP :9000| Q[QuestDB WAL tables and views]
    Q -->|Push subscriptions :9010| D[Deephaven]
    Q -->|QWP queries :9000| D
    D --> B[Tables, charts and dashboards]
    Q -. optional tier agent .-> S[S3-compatible cold storage]
    U[Browser] --> T[Traefik + OIDC]
    T --> P[Portal]
    P -->|Docker API| D
```

- **Ingestion:** one Rust service for spot and perpetual futures. Venues, symbols and channels are set in
  [config/](#configuration-tickers-and-exchanges). One writer sends every row, stamps it in commit order and
  keeps unacknowledged rows in a spool ([ingestion guide](docker/ingest/README.md)).
- **Storage:** WAL tables and materialized views. The `qdb.pubsub` plugin pushes applied rows to subscribers;
  `qdb.acl` enforces optional table / column grants.
- **Analytics:** push tables for recent rows, a Java TableDataService for whole tables, polled state tables for
  dashboards over views ([which read path](docs/notebooks.md#which-read-path)).
- **Portal (optional):** single sign-on, one Deephaven container per user, published apps, Claude chat and MCP.
- **Cold storage (optional, off by default):** storage policies convert old partitions to Parquet and can move
  them to an S3-compatible bucket.

[Architecture](docs/architecture.md) describes the services, tables, ports and persistence.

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

Open **http://localhost:10000** for Deephaven and **http://localhost:9000** for QuestDB. The base stack has no
login (the Deephaven IDE runs arbitrary Python, QuestDB REST is unauthenticated), so its ports are published on
this machine only; [Base and tenant modes](docs/architecture.md#base-and-tenant-modes) explains `BIND_ADDRESS`
and the one exception (Postgres wire 8812).

Run the main dashboard in the Deephaven console:

```python
exec(open('/data/storage/notebooks/perps_dashboard.py').read())
```

The resulting widget is named `perps_dashboard`. The first start takes a while (database, Java and Python
initialization): check `make ps` and `make logs` rather than waiting a fixed time.

## Configuration: tickers and exchanges

`config/feeds.yaml` says what is ingested (exchanges, tickers, tables, depths, intervals);
`config/exchanges/<name>.yaml` says how each exchange works (endpoints and limits with the docs
link, symbol rules, display name, colour, fees). Both are mounted read-only at `/config` in
Deephaven, the portal's servers and apps. The notebooks, dashboards and `make health` read them
through `data/deephaven/notebooks/lib/feeds_config.py`; the ingest reads the same files. Applying a
change: `make check-config` (validates every file and prints the plan; `ARGS=--online` also tries the venues),
`docker compose restart ingest`, re-run the notebook.

**Add a ticker**: one line under the exchange in `config/feeds.yaml`, e.g. `symbols: [BTC-USD,
DOGE-USD]` (stored names; the exchange file's symbol rule gives the venue's name). It appears in
the spot chart, and a perp appears in the perps and arbitrage dashboards when two exchanges list
its base coin. `{symbol: SOL-USDT-PERP, dashboards: [crossarb]}` limits a symbol to some dashboards;
`{symbol: NEW-USDT-PERP, native: NEWUSDT, contract_size: 1}` overrides the venue name or the contract size
where the exchange's rule does not fit. Worked example: add `DOGE-USD` to COINBASE, run `make check-config`
(it must list `DOGE-USD` -> `DOGE-USD` with its channels), `docker compose restart ingest`; after a minute
`select count() from trades where symbol = 'DOGE-USD'` is above 0. Nothing else changes: no code, no dashboard,
no health-check list. A symbol the venue refuses disables only itself (`ingest_health.detail`).

**Add an exchange**: three things, and nothing else changes.
1. `config/exchanges/<name>.yaml` (copy the closest one: `exchange`, `display_name`, `color`, `docs`, `channels`,
   `connection` with endpoints and limits, `symbols` rules, `books`, `health`, `fees_bps`).
2. The adapter: a folder `docker/ingest/src/venues/<name>/` that turns the venue's frames into events (parsing and
   protocol only: endpoints, limits, ping and silence times come from the exchange file), its recorded frames in
   `docker/ingest/tests/fixtures/<name>/` with a test that replays them, and one line in the venue registry.
   The contract (traits `Adapter`, `Venue`, `Ctx`) is described in `docker/ingest/src/venues/mod.rs`.
3. A block under `venues:` in `config/feeds.yaml` (exchange name, symbols, channels).

Then `make check-config ARGS=--online` (does the venue deliver?) and `docker compose restart ingest`. Dashboards, health
check and freshness limits read the same files and pick the exchange up; a test fails when an exchange name appears as
a string literal anywhere else. Config cases: `config/testdata/` (`tests/notebooks/test_feeds_config.py`).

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

The tenant stack replaces the base stack (they cannot run together). See the
[portal guide](docker/portal/README.md) for OIDC, users, TLS, app publishing, Claude chat and MCP.

## Notebooks

The dashboards and examples are in `data/deephaven/notebooks/`: `notebooks/` in the base stack's File Explorer,
`notebooks/shared/` (read-only) in a personal server. Start with `trades_live_push.py` and `perps_dashboard.py`;
`crossarb_dashboard.py` (the board above) is built at server start. The
[notebook list](data/deephaven/notebooks/README.txt) names every script and library, the
[notebooks guide](docs/notebooks.md) explains them.

```python
# Personal server: run a shared dashboard.
exec(open('/data/storage/notebooks/shared/perps_dashboard.py').read())

# Static query and bounded live subscription, in either deployment.
import qdb
snapshot = qdb.get_trades(last_nticks=1000)
from qdb_live import push_table
bbo = push_table('bbo', symbols=['BTC-USD'], capacity=200_000)
```

## Custom components

| Component | What it is | Guide |
|---|---|---|
| `qdb.pubsub` | Push subscriptions on :9010 over QuestDB's own wire protocol: applied, de-duplicated WAL rows instead of polling | [QuestDB plugin](docker/questdb/plugin/README.md) |
| `qdb.acl` | Optional JWT authentication and table / column grants for REST, QWP, ILP/HTTP and :9010 | [QuestDB plugin](docker/questdb/plugin/README.md#access-control-optional) |
| Storage policies + `qdb.tier` | `TO PARQUET` / `TO REMOTE` / `DROP REMOTE` for ageing partitions; off by default | [Storage policies](docker/questdb/STORAGE_POLICY.md), [cold storage](docker/questdb/COLD_STORAGE.md) |
| `qdb-deephaven-{common,push,tds}.jar` | Deephaven client of `qdb.pubsub`: a subscription becomes a blink, ring or append-only table, or a whole paged table with a pushed tail | [Deephaven plugin](docker/deephaven/plugin/README.md) |
| Portal | Sign-in, per-user servers, published apps, Claude / MCP | [Portal](docker/portal/README.md) |

## Commands

| Command | Purpose |
|---|---|
| `make build`, `make up` | Build and start the base stack (also the routine update) |
| `make down` | Stop every Compose project of this checkout, personal and app containers included; keeps data |
| `make ps`, `make logs`, `make test` | Status, logs, a quick check that the services and tables answer |
| `make health` | Health check: feed freshness per venue, ingest counters, WAL lag, views, disk, push probe |
| `make pytest` | Python unit tests (no QuestDB) |
| `make test-ingest` | Rust ingest: format, clippy, tests in a capped container (no QuestDB) |
| `make check-config` | Validate `config/` with the ingest image (`ARGS=--online` also tries the venues) |
| `make logs-ingest` | Follow the ingest logs |
| `make backup`, `make restore-drill`, `make restore` | Consistent copy of `data/questdb`, a test restore into a throwaway QuestDB, a real restore |
| `make tenants-up`, `make cold-up` | Tenant stack; base stack with the cold-storage overlay |

`make rebuild` and `make clean` run `docker compose down -v`, which deletes the named volumes, including the
ingest spool (`ingest-spool`); `make build_with_drop` stops the ingest and drops the market-data tables and views.
Each prints what it deletes and asks first (`FORCE=1` skips the question); none of them is a routine restart.
`make test` exits 1 when a check failed.
[Operations](docs/operations.md) has the details, backup and restore, CI and the upgrade runbook; the
[documentation index](docs/README.md) lists every guide.

## License

MIT ([LICENSE](LICENSE)).
