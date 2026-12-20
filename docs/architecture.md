# Architecture

What runs, where the data lives and how the modes differ. Commands are in [operations.md](operations.md);
the Dockerfiles, compose files and `constraints.txt` files are the authoritative version pins.

## Components

| Component | Version / image | Role |
|---|---|---|
| QuestDB | `questdb-pubsub:10.3.0` (`docker/questdb`) | Built from source with the storage-policy patch, plus the `qdb.pubsub` / `qdb.acl` / `qdb.tier` plugin jar |
| Deephaven | `deephaven-qdb:43.1` (`docker/deephaven`) | `ghcr.io/deephaven/server-ui:43.1` plus the `qdb-deephaven-{common,push,tds}` jars, the QuestDB Java client 1.3.13 and the notebooks' Python packages |
| Ingest | `questdb-ingest:latest` (`docker/ingest`, Rust 1.95) | Exchange feeds, order books, the one writer (questdb-rs 7.3.0, QWP over WebSocket), schema, spool |
| Portal (tenant mode) | `qdb-portal` (`docker/portal`), pydeephaven 43.1.0 | Per-user Deephaven containers, notebook tools, published apps, Claude chat / MCP |
| Traefik, oauth2-proxy, Keycloak + PostgreSQL (tenant mode) | `traefik:v3.6`, `v7.12.0`, 26.4, 17 | Routing, OIDC browser sessions, optional bundled identity provider |
| rclone (cold tier) | 1.71.1 | Local S3-compatible stand-in for development |

Both Java plugins compile inside their image build against the exact runtime they run in. A QuestDB version
change also means rebasing `docker/questdb/questdb-patches/0001-storage-policies.patch`
([upgrade runbook](operations.md#upgrading-questdb-or-deephaven-runbook)).

## Data flow

```
exchanges --WebSocket--> ingest (feeds -> books -> ONE writer) --QWP :9000--> QuestDB WAL tables
QuestDB --QWP queries :9000 (static reads, polled views)--------------------------------> Deephaven
QuestDB --qdb.pubsub :9010 (applied WAL rows, pushed)--> qdb-deephaven-push / -tds jars --> Deephaven tables
Deephaven --Barrage--> browser
```

- **Ingest** ([README](../docker/ingest/README.md), [perps.md](perps.md)): one service creates the tables and views,
  reads `config/` (spot: Coinbase, Kraken, Bitstamp; perps: Deribit, OKX, Hyperliquid, Bybit, Binance USD-M) and
  runs one connection task per venue chunk. Its one writer is the only sender of `trades`, `orderbooks`, `bbo` and
  `perps_liquidity`; it flushes at most every 10 ms and keeps unacknowledged rows in a spool volume.
- **Storage**: WAL tables and materialized views (below). The `qdb.pubsub` plugin tails applied WAL transactions and
  pushes each row once ([QuestDB plugin](../docker/questdb/plugin/README.md)).
- **Deephaven**: push tables for recent rows, the Java TableDataService for whole tables, polled state tables for
  views, static Arrow reads. [Which read path to use](notebooks.md#which-read-path).

## Data model

Created by the ingest at every start (`docker/ingest/src/schema/`); this section is the one home of the schema and
timestamp tables. Every table is WAL. The designated `timestamp` is TIMESTAMP_NS (nanoseconds), except `ingest_stats`,
which is a plain TIMESTAMP (microseconds, the time the row was written): Deephaven rejects microsecond tables, so
read it with static or polled reads (`qdb.to_table()`, `qdb_feed`), not with `push_table` / `tds_table`. An existing
table can differ from these creation defaults: check `SHOW CREATE TABLE` and `table_partitions()` before changing
retention or schema. A fresh init is checked against the frozen `docker/ingest/tests/golden/schema.json`.

| Object | Contents | Partition | TTL | DEDUP keys |
|---|---|---|---|---|
| `trades` | Spot and perps trades; `size` in base coin, `size_native`, `contract_*`, `notional_usd` | HOUR | 3 DAYS (`QUESTDB_RETENTION`) | `timestamp, exchange, symbol, trade_id` |
| `orderbooks` | Book snapshots, `bids` / `asks` as `DOUBLE[][]` ([orderbooks.md](orderbooks.md)) | 5 MINUTES | 1 HOUR | `timestamp, exchange, symbol, receipt_timestamp` |
| `bbo` | Top of book: Coinbase and Kraken spot, Hyperliquid perps | HOUR | 1 DAY (`QUESTDB_BBO_TTL`) | as `orderbooks` |
| `perps_liquidity` | Spread, depth, slippage and book reach per instrument, ~1 row/s | HOUR | 3 DAYS | as `orderbooks` |
| `ingest_stats` | Counters, state and lag per source (`worker` column) and channel, every 10 s | DAY | 30 DAYS | none |
| `orderbooks_1s` | Materialized view: 1 s book snapshots, written per closed 5 s period (~6 s behind) | HOUR | 3 DAYS | |
| `perps_trades_10s` | Materialized view: price / volume / flow per closed 10 s bucket (+ 2 s delay) | HOUR | 2 DAYS | |
| `perps_liquidity_1m` | Materialized view: liquidity aggregates, refreshed every 5 s | HOUR | 3 DAYS | |
| `ingest_health` | SQL view: newest `ingest_stats` row per source and channel | | | |

**Which timestamp for what** (the same on `trades`, `orderbooks`, `bbo`, `perps_liquidity`):

| Column | Meaning | Use it for |
|---|---|---|
| `timestamp` | The writer's stamp `max(now_ns, previous + 1)`: strictly increasing, commit order | Freshness, ordering, "newest row" |
| `receipt_timestamp` | When the ingest received the information | As-of joins, latency, a "latest" that does not depend on replays |
| `exchange_timestamp` | The venue's own clock | Venue time |

Details, joins and the delivery guarantees: [ingest README](../docker/ingest/README.md#timestamps).

The materialized views write closed buckets only: a reader that needs the open bucket takes it from the base table. The ingest
ALTERs a live table only when its state differs, because every ALTER ends the push subscriptions on that table.
Partition size is fixed at CREATE (`QUESTDB_PARTITIONS`, e.g. `bbo=15 MINUTES`); only `orderbooks` uses minute
partitions, so its 1 hour TTL keeps about 1 h 05 and drops 5 minutes at a time
([measurement](performance.md#questdb-1030-merge-append-and-partition-size-2026-12-14)).

## Base and tenant modes

`make up` starts the base stack: QuestDB, the ingest and one anonymous Deephaven server. `make tenants-up` starts
the tenant stack instead: portal, Traefik, oauth2-proxy and (profile `keycloak`) the bundled identity provider;
personal `dh-<user>` containers are created through the Docker API and the shared Deephaven server runs only with
the `shared-dh` profile. The two cannot run together (same subnet and host ports). `make cold-up` adds the
cold-storage overlay to the base stack.

| Endpoint | Base | Tenant |
|---|---|---|
| Deephaven IDE | `http://localhost:10000`, no login | `http://<user>.dh.localhost:8000/ide/` |
| Portal | not started | `http://dh.localhost:8000/` |
| QuestDB HTTP / QWP 9000, pub/sub 9010 | `BIND_ADDRESS` (default `127.0.0.1`), no authentication | `127.0.0.1`, authenticated |
| QuestDB TCP ILP 9009 | `BIND_ADDRESS`, unused by this repo | disabled |
| QuestDB Postgres wire 8812 | all addresses, admin / quest, on purpose (external SQL tools) | `127.0.0.1`, admin only |
| Keycloak / MCP | not started | `http://keycloak.dh.localhost:8000/`, `http://mcp.dh.localhost:8000/mcp` when enabled |

In the base stack the Deephaven IDE runs arbitrary Python without a login and QuestDB REST has no authentication,
which is why those ports are bound to this machine. `BIND_ADDRESS=0.0.0.0` (shell or `.env`) opens them on purpose;
a single address, such as a VPN address, replaces `127.0.0.1`, so `localhost` and the Makefile targets stop
reaching the stack.

In tenant mode QuestDB enforces access: identity-provider groups `qdb-<group>` become JWT grants checked on REST,
QWP and the push port. Limits to know (details: [portal README](../docker/portal/README.md)):

- A JWT user named `admin` is not a superuser unless its groups grant that role.
- Grant changes reach live streams within seconds, but an established stream is not ended by browser logout.
- Published apps run as their own identity `app-<name>` with the console disabled; viewers see the app's output.
  Changing viewers or groups rotates app keys by redeploying, which briefly interrupts the app.

## Persistence

| State | Location |
|---|---|
| QuestDB database | bind mount `./data/questdb` (gitignored) |
| Base Deephaven notebooks and files | bind mount `./data/deephaven` (`/data/storage`) |
| Ingest spool (rows QuestDB has not acknowledged) | named volume `ingest-spool` |
| Personal notebooks and files | named volume `dhdata-<user>`; the repository notebooks are mounted read-only at `notebooks/shared` |
| Portal state, app versions, OAuth state; app grants | volumes `portal-state` (`/var/lib/portal`), `portal-acl` |
| Keycloak database | its PostgreSQL named volume |
| Development cold bucket | named volume `cold-s3` |

Notebook files survive a server restart; live Python variables and ticking tables do not. `make down` keeps all
volumes; `make rebuild`, `make clean` and any `down -v` delete the named volumes (the ingest spool included) but
never the bind mounts. Every service restarts `unless-stopped` and rotates its Docker log (3 x 50 MB).

## Storage policies and cold storage

Off by default. The patched QuestDB build accepts `ALTER TABLE t SET STORAGE POLICY(TO PARQUET 1 DAY)`; the remote
stages (`TO REMOTE`, `DROP REMOTE`) need the cold tier, `make cold-up`. Guides:
[storage policies](../docker/questdb/STORAGE_POLICY.md), [cold storage](../docker/questdb/COLD_STORAGE.md).

## What is and is not verified

CI ([operations.md](operations.md#ci)) builds every image, runs the Python and Rust unit suites, the plugin checks and
the ingest's table creation against a real QuestDB (compared with the frozen
`docker/ingest/tests/golden/schema.json`); the ingest's kill / restart scenarios
(`docker/ingest/tests/integration.py`) run in the disposable stack. The disposable end-to-end stack
([docker/e2e](../docker/e2e/README.md)) covers live ingest, notebooks, exactness of the Deephaven tables, kills and
restarts, backup and restore; it is run by hand before a release. The tenant stack (SSO, access matrix), the cold
tier and the storage-policy checks have their own manual harnesses, named in their guides. Known gaps are listed in
the [roadmap](ROADMAP.md#known-gaps). Measured numbers, with dates, are in [performance.md](performance.md).
