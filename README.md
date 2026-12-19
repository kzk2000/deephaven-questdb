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
    E[Exchange WebSockets] --> C[Cryptofeed workers]
    C -->|QWP / HTTP :9000| Q[QuestDB WAL tables and views]
    Q -->|Push subscriptions :9010| D[Deephaven]
    Q -->|QWP queries :9000| D
    D --> B[Tables, charts and dashboards]
    Q -. optional tier agent .-> S[S3-compatible cold storage]
    U[Browser] --> T[Traefik + OIDC]
    T --> P[Portal]
    P -->|Docker API| D
```

- **Ingestion:** cryptofeed 3.0.1, sharded workers, trade deduplication, top-of-book
  rows (`bbo`), conflated order books, and perps depth/slippage metrics. Configure venues,
  symbols and channels in [feeds.yaml](config/feeds.yaml) (see Configuration below). One shared writer sends
  `trades`, `orderbooks`, `bbo` and `perps_liquidity` and stamps every row `timestamp =
  max(now, previous + 1)` (commit order); `receipt_timestamp` is cryptofeed's receipt time and
  `exchange_timestamp` the venue's (see [orderbooks](docs/orderbooks.md)). The checked-in
  configuration uses a **50 ms** flush interval and retains unacknowledged writes
  in a persistent client spool. Set `INGEST_ORDERBOOKS=0` to run without `orderbooks` rows.
- **Storage:** WAL tables and materialized views. The `qdb.pubsub` plugin tails
  applied WAL transactions; `qdb.acl` enforces optional table/view/column grants.
- **Analytics:** Java push tables for recent live rows, the Java TableDataService for whole
  tables paged from QuestDB plus a pushed tail, polling state tables for dashboards over views.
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
QuestDB. The base stack uses anonymous Deephaven access (arbitrary Python) and
unauthenticated QuestDB REST, so Deephaven (10000) and QuestDB REST / QWP / ILP / pub/sub
(9000, 9009, 9010) are published on **this machine only** (`127.0.0.1`). To reach them from
elsewhere on purpose, set `BIND_ADDRESS=0.0.0.0` (all addresses, only behind a firewall you
trust) in the shell or in a `.env` file next to `docker-compose.yml`. A single address, such as
the Tailscale one, REPLACES `127.0.0.1`: `localhost`, `make health` and the Makefile's other
targets then stop reaching the stack. The Postgres wire port 8812 (admin / quest)
stays published on all addresses, on purpose.

Run the main dashboard in the Deephaven console:

```python
exec(open('/data/storage/notebooks/perps_dashboard.py').read())
```

The resulting widget is named `perps_dashboard`. Startup includes database and
Java/Python initialization; use service logs and health status rather than a fixed
30-second wait.

## Configuration: tickers and exchanges

`config/feeds.yaml` says what is ingested (exchanges, tickers, tables, depths, intervals);
`config/exchanges/<name>.yaml` says how each exchange works (endpoints and limits with the docs
link, symbol rules, display name, colour, fees). Both are mounted read-only at `/config` in
Deephaven, the portal's servers and apps. The notebooks, dashboards and `make health` read them
through `data/deephaven/notebooks/lib/feeds_config.py`; the ingest reads the same files. Applying a
change: restart the ingest, re-run the notebook.

**Add a ticker**: one line under the exchange in `config/feeds.yaml`, e.g. `symbols: [BTC-USD,
DOGE-USD]` (stored names; the exchange file's symbol rule gives the venue's name). It appears in
the spot chart, and a perp appears in the perps and arbitrage dashboards when two exchanges list
its base coin. `{symbol: SOL-USDT-PERP, dashboards: [crossarb]}` limits a symbol to some dashboards.

**Add an exchange**: write `config/exchanges/<name>.yaml` (copy the closest one: `exchange`,
`display_name`, `color`, `docs`, `channels`, `connection`, `symbols` rules, `fees_bps`), add the
adapter to the ingest, then a block under `venues:` in `feeds.yaml`. Dashboards, health check and
freshness limits pick it up; nothing else changes. Check with `config/testdata/` style cases
(`docker/cryptofeed/tests/unit/test_feeds_config.py`).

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
Claude chat and MCP. `make up` starts the base deployment; a tenant
deployment is started with `make tenants-up`
(see [Base stack and tenant mode](docs/CURRENT_STATUS.md#current-base-stack)).

## Shared notebooks

In a personal server, open `notebooks/shared/` in the File Explorer. In the base
stack, these files are directly under `notebooks/`.

| Main script | Purpose |
|---|---|
| `perps_dashboard.py` | Perps liquidity, prices, basis, volume and flow |
| `ingest_dashboard.py` | Worker health and ingestion metrics |
| `trades_live_push.py` | Recent live trades from the Java push client |
| `orderbooks_live.py` | Live order books (Java TableDataService) |
| `trades_chart_live.py` | Interactive TradingView candles and tick charts |
| `crossarb_dashboard.py` | Cross-exchange arbitrage board (gross/net edge, size, profit) |

`examples/` holds the static and alternative demos (including `portal_publish_demo.py` and
`trades_live_paged_history.py`); `lib/` holds the support modules (`qdb`, `qdb_live`, `qdb_feed`, ...). Shared
files are read-only in personal servers; save your own notebooks outside `shared/`. Details:
[notebooks guide](docs/notebooks.md).

```python
# Personal server: run a shared dashboard.
exec(open('/data/storage/notebooks/shared/perps_dashboard.py').read())

# Static query and bounded live subscription, in either deployment.
import qdb
snapshot = qdb.get_trades(last_nticks=1000)
from qdb_live import push_table
bbo = push_table('bbo', symbols=['BTC-USD'], capacity=200_000)
```

## Extensions: how the pieces fit

Three pieces of custom code sit between the exchanges and the browser. Each has one
authoritative document.

```
 exchanges --WebSocket--> cryptofeed workers --QWP/WebSocket :9000--> QuestDB WAL tables
                                                                         |
   polling paths (QWP :9000)                                             | applied WAL txns
     qdb.get_*, qdb_feed (SQL)  <---------------------------------------+
                                                                         v
                                                  qdb.pubsub  :9010 (QWP egress, SUBSCRIBE)
                                                                         |
                                                       questdb-client (Java, in Deephaven)
                                                         qdb-deephaven-push.jar / -tds.jar: QWP batch -> chunks
                                                                         |
                                           StreamToBlinkTableAdapter + requestRefresh()
                                                                         |
                                                    blink / ring / append-only table
                                                                         |
                                           Barrage (-Dbarrage.minUpdateInterval=100) --> browser
```

| Extension | What it is | Document |
|---|---|---|
| `qdb.pubsub` | Push subscriptions on :9010 over QuestDB's QWP egress protocol: applied, de-duplicated WAL rows instead of polling | [QuestDB plugin](docker/questdb/plugin/README.md) |
| `qdb.acl` | Optional JWT authentication and table/column grants for REST, QWP, ILP/HTTP and :9010 | [QuestDB plugin](docker/questdb/plugin/README.md#access-control-optional) |
| Storage policies + `qdb.tier` | `TO PARQUET` / `TO REMOTE` / `DROP REMOTE` for ageing partitions; **off by default** | [Storage policies](docker/questdb/STORAGE_POLICY.md), [cold storage](docker/questdb/COLD_STORAGE.md) |
| `qdb-deephaven-{common,push,tds}.jar` | Deephaven-side client of `qdb.pubsub`: a subscription becomes a blink, ring or append-only table (`push`), or a whole paged table with a pushed tail (`tds`, the Java TableDataService) | [Deephaven plugin](docker/deephaven/plugin/README.md) |

Which Deephaven read path to use:

| Need | Use |
|---|---|
| Recent rows, lowest latency (a few ms to Deephaven) | `qdb_live.push_table` (`qdb-deephaven-push.jar`) |
| A whole table of any size, exact, paged from QuestDB, new rows pushed | `qdb_live.tds_table` (Java TableDataService, `qdb-deephaven-tds.jar`; needs the current `qdb.pubsub` plugin: `HISTOGRAM ... WHERE` and `PROGRESS`) |
| Results of a view, `LATEST ON` or aggregate (dashboards) | `qdb_feed.feed_query` (polls, small state tables) |
| One-off analysis | `qdb.get_trades` / `qdb.run_query` (static Arrow over QWP) |

Storage policies and cold storage are **off by default**: no table has a policy and
`QDB_TIER_ENABLED` is unset in `docker-compose.yml` (`SELECT tier_status()` answers
"cold storage is not enabled"). Local Parquet conversion is enabled per table with
`ALTER TABLE t SET STORAGE POLICY(TO PARQUET 1 DAY)`; the cold tier needs `make cold-up`
(see the two guides above).

## Operations and tests

| Command | Purpose |
|---|---|
| `make build`, `make up` | Build and start the default base deployment |
| `make down`, `make tenants-down` | Stop all Compose projects from this checkout, including personal/app containers; retain data |
| `make ps`, `make logs`, `make test` | Base status, logs and health/data checks |
| `make pytest` | Pinned Python unit suite (no QuestDB) |
| `make pytest-integration` | Integration and simulation tests; need a disposable QuestDB (`QUESTDB_TEST_PORT`), refuse the live ports |
| `python -m unittest discover -s docker/portal/test` | Portal tests (79 `test_` methods in 6 files at 2026-12-13) |
| `make health` | Health check (`scripts/health_check.py`): feed freshness per venue, ingest counters, WAL lag, views, write amp, disk, push probe; one line per problem, exit 1. `--json`, `--webhook URL` (POST only when unhealthy), `--set key=value` thresholds |
| `make backup` | Consistent copy of `data/questdb` into `backups/questdb-<timestamp>.tar` (gitignored) |
| `make restore-drill BACKUP=backups/<file>.tar` | Unpack a backup into a throwaway QuestDB (own container/ports, data in /tmp), verify, remove |
| `make restore BACKUP=backups/<file>.tar` | Replace `data/questdb` from a backup (asks; `FORCE=1` skips) |
| `make clean` | Stop the stack and remove its compose volumes (asks; `FORCE=1` skips); `data/questdb` stays |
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

Backup and restore (`make backup` / `make restore`) use QuestDB's `CHECKPOINT CREATE` /
`CHECKPOINT RELEASE` around a plain `tar` of `data/questdb`. QuestDB keeps every rewritten
partition version while a checkpoint is held, so the checkpoint is released as soon as the
(uncompressed) copy is done (measured: ~1 minute for 2 GB, during which the live write load adds
~9 GB of partition versions that are purged afterwards and partly end up in the tar; `docker
compose stop cryptofeed` first gives a lean backup); compress the tar afterwards. Restore stops QuestDB, moves the
current contents of `data/questdb` aside into `data/questdb/.pre-restore-<timestamp>/` (delete it
once the restore is verified), unpacks the backup, places QuestDB's `_restore` marker and starts
QuestDB again; the directory itself is kept (it carries the Dropbox ignore attribute). Rows
written after the backup are lost.

`make backup` keeps the newest `BACKUP_KEEP` (default 7) `backups/questdb-*.tar` and deletes older
ones after a successful new backup. Nothing schedules it; a sample crontab line (daily 03:30, not
installed by this repo). Stopping cryptofeed for the copy gives a lean backup but pauses ingest;
the checkpoint alone already makes the copy consistent, so leaving it running is fine:

    30 3 * * * cd /path/to/deephaven-questdb && make backup BACKUP_KEEP=7 >> backups/cron.log 2>&1

`make restore-drill BACKUP=backups/<file>.tar` (`scripts/restore_drill.sh`) proves a backup is
usable without touching the live stack: it unpacks into a temporary data dir, starts a throwaway
`qdb-restore-drill` container (ports 39000/39010/39812), checks tables, view status, row counts,
DEDUP keys and a pub/sub `SUBSCRIBE`, then removes both. About 30 s for a 2.2 GB backup.

CI (`.github/workflows/ci.yml`, jobs run on every push and pull request unless noted; runs of one
ref cancel each other):

| Job | What it checks |
|---|---|
| `ruff` | `ruff` format and check on `docker/cryptofeed`, `docker/portal`, `data/deephaven/notebooks`, `docker/deephaven/app.d`, `scripts` (not `docker/questdb/plugin/test/tier/*` nor the other plugin test scripts) |
| `cryptofeed-py313` | cryptofeed unit tests on Python 3.13 with cryptofeed installed (no QuestDB; the venue subclass tests run), plus `tests/ops` |
| `notebook-lib-py312` | the notebook library tests (the files listed in the job) on Python 3.12 |
| `tds` | the pure-Java TDS core tests (`docker/deephaven/plugin/tds/test.sh`, JDK 25) |
| `portal` | portal unit tests (needs the built frontend and pydeephaven) |
| `static` | actionlint, shellcheck `-S warning`, hadolint of every Dockerfile, `docker compose config -q` of the three compose files |
| `pip-audit` | known advisories of the pinned dependency sets (report only) |
| `docker-build` (pull requests, master, manual) | all four images built with the GitHub Actions layer cache |
| `questdb-integration` (pull requests, master, manual) | the stock-flavor plugin image as a real QuestDB for `tests/integration` + `tests/simulation`, `pubsub_checks.py`, `acl_checks.py` and the plugin unit checks |

Docker base images are pinned as exact tag plus `@sha256` digest (the digest is what is pulled);
the Maven `questdb-client` jar is checked against a sha256; third-party actions are pinned by SHA.

## Verification and documentation

The October 26 review (QuestDB 10.1.0, Deephaven 42.7; retired into git history, see
[docs/history](docs/history/README.md)) validated image builds, live read paths, dashboards, SSO,
ACL/data-loss regressions, and cold-storage recovery/stress tests. Snapshot/reconnect races and
parts of app/MCP runtime behavior remain outside that assurance; this is not a blanket
production-readiness claim. The 2026-12-05 upgrade to QuestDB 10.2.0 and Deephaven 43.1 is
recorded in [CURRENT_STATUS.md](docs/CURRENT_STATUS.md#2026-12-05-questdb-1020--deephaven-431).
Current test counts are not repeated here: run `make pytest`, the portal unittest command above
and the CI jobs (counts go stale; at 2026-12-13 the portal suite has 79 test methods).

- [Documentation index](docs/README.md) (operations, performance, notebooks, perps)
- [Architecture, deployment and current validation](docs/CURRENT_STATUS.md)
- [Ingestion and scaling](docker/cryptofeed/INGEST.md)
- [Portal, published apps and Claude/MCP](docker/portal/README.md)
- [QuestDB pubsub / ACL plugin](docker/questdb/plugin/README.md)
- [Deephaven Java plugin](docker/deephaven/plugin/README.md)
- [Storage policies](docker/questdb/STORAGE_POLICY.md) and [cold storage](docker/questdb/COLD_STORAGE.md)
- [Historical records](docs/history/README.md)

## License

The repository's own code is MIT ([LICENSE](LICENSE)), with one exception: the ingest service in
`docker/cryptofeed/` installs and builds on cryptofeed 3.0.1, which is licensed **AGPL-3.0-or-later**
(with an additional attribution term), and its dependency order_book 1.2.1 is **GPL-3.0-or-later**.
`src/coinbase.py` (which replaces cryptofeed's Coinbase module) and the Binance, Bybit, OKX and
perps feed modules are derived from cryptofeed, so the MIT licence does not cover them as a
combined work with it; whether and how the copyleft terms reach users of a deployment is not
decided here (see [docker/cryptofeed/NOTICE](docker/cryptofeed/NOTICE)). The other components
(Deephaven plugins, QuestDB plugin, portal, notebooks) do not use cryptofeed.

> This product includes software developed by Bryant Moscon (https://github.com/bmoscon/cryptofeed)
