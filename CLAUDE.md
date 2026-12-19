# deephaven-questdb

Real-time crypto analytics stack. Cryptofeed streams trades, top of book and orderbooks (spot: Coinbase, Bitstamp,
Kraken; perps: Deribit, OKX, Hyperliquid, Binance, Bybit) into QuestDB. Deephaven reads QuestDB as static
snapshots, pushed tables and live tables. Detail lives in the guides linked below: this file keeps the invariants.

## Architecture

```
Exchanges -> cryptofeed workers -> shared writer (one QWP sender, stamps rows) -> QuestDB 10.3.0 :9000 (WAL tables)
QuestDB -> QWP queries :9000 (static, polled) + qdb.pubsub push :9010 -> Deephaven server-ui 43.1 (UI :10000)
Optional: portal + Traefik + oauth2-proxy (docker-compose.tenants.yml), cold tier (docker-compose.cold.yml)
```

Host ports: 9000, 9009, 9010 and Deephaven 10000 are published on `127.0.0.1` only (anonymous Deephaven and
unauthenticated REST); `BIND_ADDRESS=0.0.0.0` opens them on purpose (a single ip REPLACES localhost, so `make health` etc. fail). Postgres wire :8812
stays exposed on all addresses by QuestDB (admin/quest), kept on purpose for external SQL tools and future services; no client in this repo uses it today. Services `deephaven`,
`questdb`, `cryptofeed` on network `quest_ntw`; limits, JVM options and QuestDB env: [docs/operations.md](docs/operations.md).
`./data/deephaven` = `/data/storage` (notebooks on PYTHONPATH), `./data/questdb` = QuestDB data (gitignored).

## Schema (`docker/cryptofeed/src/init_questdb_tables.py`)

All `timestamp` columns are TIMESTAMP_NS. All tables are WAL, PARTITION BY HOUR except `orderbooks` (5 MINUTES: TTL 1 HOUR
keeps ~1 h 05, drops 5 min at a time) and `ingest_stats` (DAY): defaults of `PARTITIONS` in init, per table
`QUESTDB_PARTITIONS="bbo=15 MINUTES,..."` (10.3.0: 5/10/15/20/30 MINUTES; fixed at CREATE, init only warns on a mismatch;
TTL must be a whole number of partitions, `check_partitions`). Sub-hour partitions measured no better or worse on write
amp / CPU / latency (2026-12-14 A/B, `docs/performance.md`), so the other tables stay HOUR (fewer files).

| Object | Designated `timestamp` | TTL | DEDUP keys |
|---|---|---|---|
| `trades` | shared writer's stamp | 3 DAYS | `timestamp, exchange, symbol, trade_id` |
| `orderbooks` (`bids`/`asks` `DOUBLE[][]`) | writer stamp | 1 HOURS | `timestamp, exchange, symbol, receipt_timestamp` |
| `bbo` (top of book, spot + Hyperliquid) | writer stamp | 1 DAY | same as orderbooks |
| `perps_liquidity` | writer stamp | 3 DAYS | same as orderbooks |
| `ingest_stats` | cryptofeed worker | 30 DAYS | none |
| views `orderbooks_1s` (5 s period), `perps_trades_10s` (10 s period + 2 s delay), `perps_liquidity_1m`, `ingest_health` | sampled | 3 / 2 / 3 DAYS, SQL view | none |

`RETENTION` / `QUESTDB_RETENTION` default 3 DAYS; `ensure_ttl` ALTERs a live table once when it differs (each ALTER
ends push subscriptions on that table, so init only alters when state differs). `spot_trades_10s`, `quotes` and
`quotes_1s` were dropped. Views `orderbooks_1s` / `perps_trades_10s` write CLOSED periods only (`REFRESH IMMEDIATE
PERIOD`, `PERIOD_REFRESH` in init): a reader needing the open bucket takes it from the base table; late rows are
still merged into closed buckets. 10.2.0 and 10.3.0: `REFRESH EVERY` minimum is 1m, views cannot contain LIMIT or nested
window functions. `ingest_stats` is the only DAY table. Per-table notes: [docs/orderbooks.md](docs/orderbooks.md),
[docs/perps.md](docs/perps.md).

## Key files

- `Makefile` (no `start`: `make build && make up`, or `make rebuild`), `scripts/health_check.py` (`make health`),
  backup / restore, CI, upgrade runbook: [docs/operations.md](docs/operations.md).
- `config/`: `feeds.yaml` (what is ingested) and `exchanges/<name>.yaml` (how each exchange works: limits, symbol
  rules, names, colours, fees), mounted read-only at `/config`; read by `data/deephaven/notebooks/lib/feeds_config.py`
  (notebooks, dashboards, `scripts/health_check.py`), invalid / valid examples in `config/testdata/`. Add a ticker or
  exchange there, never in code (README "Configuration").
- `docker/cryptofeed/`: `feeds.yaml` (the Python ingest's own copy until it is removed) -> `src/ingest/supervisor.py` (init tables, plan, restart children) ->
  `worker.py` (uvloop shards) + `shared_writer.py` / `writer_channel.py` (the one writer) + `handlers.py`,
  `stats.py`; `src/questdb_writer.py` (`QuestDBWriter`, questdb SDK pinned 6.1.0); `src/perps*.py`,
  `liquidity.py`; `src/coinbase.py` overwrites cryptofeed's (no-auth hack, guarded by the 3.0.1 pin). Protocol, acks,
  guards, flush modes, env vars: [docker/cryptofeed/INGEST.md](docker/cryptofeed/INGEST.md); perps, liquidity, bbo,
  venues: [docs/perps.md](docs/perps.md).
- `docker/questdb/plugin/` (`qdb.pubsub` push on :9010, `qdb.acl`, `qdb.tier`): [README](docker/questdb/plugin/README.md);
  storage policies and cold tier: `docker/questdb/STORAGE_POLICY.md`, `COLD_STORAGE.md`.
- `docker/deephaven/plugin/` (`common` / `push` / `tds` jars; `QuestDb.blink/ring/appendOnly`, Java TableDataService):
  [README](docker/deephaven/plugin/README.md).
- `data/deephaven/notebooks/` (`lib/qdb.py` QWP static reads, `qdb_live.py` push + TDS, `qdb_feed.py` polled views,
  dashboards): [docs/notebooks.md](docs/notebooks.md).
- `docker/portal/` (multi-tenant mode: SSO, per-user servers, apps, Claude/MCP): [README](docker/portal/README.md).
- Tests: `docker/cryptofeed/tests/` ([README](docker/cryptofeed/tests/README.md)), `tests/ops`, portal
  `python -m unittest discover -s docker/portal/test`, Java `docker/deephaven/plugin/tds/test.sh`.
- Docs index: [docs/README.md](docs/README.md); measured numbers: [docs/performance.md](docs/performance.md); status,
  roadmap, retired code: [docs/CURRENT_STATUS.md](docs/CURRENT_STATUS.md), [docs/ROADMAP.md](docs/ROADMAP.md),
  [docs/history/README.md](docs/history/README.md).
- Ruff: line length 100, target py312 (the oldest Python the notebook libs must run on; Deephaven 43.1 ships 3.14,
  cryptofeed runs 3.13), double quotes. Pytest testpaths `docker/cryptofeed/tests`.

## Optional modes

- Storage policies (`TO PARQUET`) and the cold tier (`TO REMOTE`, `make cold-up`) are OFF by default: no table has a
  policy and `QDB_TIER_ENABLED` is set only in `docker-compose.cold.yml` (`docker/questdb/STORAGE_POLICY.md`,
  `COLD_STORAGE.md`). `QUESTDB_FLAVOR=stock` builds the released image without the source patches.
- Multi-tenant mode (`docker-compose.tenants.yml`, `make tenants-up`, `docker/portal/setup.sh`): Traefik +
  oauth2-proxy + OIDC, one Deephaven container per user, QuestDB ACLs from IdP groups `qdb-<g>`, published apps,
  Claude chat and MCP. It cannot run together with the base stack (same subnet and host ports): see the portal README.
  Portal tests need no Docker.

## Upgrading QuestDB or Deephaven (runbook; steps in [docs/operations.md](docs/operations.md))

1. Bump the version ARGs (`QUESTDB_VERSION`, `DEEPHAVEN_IMAGE`, `QDB_CLIENT_VERSION`, `PYDEEPHAVEN_VERSION`, JDK images, IDE patch).
2. `docker compose build questdb deephaven`; a compile error = a moved internal API (each plugin README lists them).
3. Diff QuestDB's `/docker-entrypoint.sh` JVM flags and `SecurityContext.java` (new read-type `authorize*` -> override in `AclSecurityContext`).
4. Verify on a disposable container, never the live stack (the writing test scripts refuse the default ports unless `QDB_TEST_ALLOW_DEFAULT_PORTS=1`): `verify.py`, `plugin/test/tds/`, `pubsub_checks.py`, `acl_checks.py`, `measure.sh`, the portal access matrix.
5. If a QuestDB source patch no longer applies, rebase it (`questdb-patches/`, `git am`, policy and tier tests).
6. Deploying the shared-writer rename (spool dir `ingest-books-ingest-0` -> `ingest-writer-ingest-0`): stop cryptofeed cleanly, check the old spool dir holds no `sf-*` file (`.lock*` always stay), then start the new image; `make clean` only after (steps in operations.md).

## How to run

- First run: `make rebuild`, wait ~30 s, `make test`. Deephaven http://localhost:10000, QuestDB http://localhost:9000.
- Wrong timestamp type on tables: `make build_with_drop`. Format: `make format`. Tests: `make pytest` (unit); `make pytest-integration` needs a
  disposable QuestDB (`QUESTDB_TEST_PORT`) and refuses the live ports.

## Invariants

- **DH editor overwrites files**: closing a notebook in the Deephaven UI writes its (possibly stale) editor buffer
  back to `data/deephaven/notebooks/`. Close files in the UI before editing them from outside; re-check `git diff`.
- **Tests are isolated**: `docker/cryptofeed/tests` write to throwaway `test_*` tables, never to live `trades` /
  `orderbooks`. Never call `init_tables()` against live tables from tests (use `ensure_trades_table(..., table=<test_*>)`).
  Never ALTER without need: every ALTER ends all push subscriptions on that table.
- **TIMESTAMP_NS**: tables must be nanosecond; if ingest writes beat the DDL QuestDB auto-creates microsecond
  tables (init uses `IF NOT EXISTS`, a sleep and a schema check). Deephaven rejects MICROSECOND, so static loads go
  through `qdb.to_table()`.
- `amount` of cryptofeed is stored as `size`.
- **Which timestamp for what** (same on trades, orderbooks, bbo, perps_liquidity; one shared writer stamps
  `max(now_ns, previous + 1)`): `timestamp` = writer stamp, strictly increasing, commit order (freshness, ordering,
  Deephaven TDS settle 0); `receipt_timestamp` = when cryptofeed received it (as-of joins, latency, replay-independent
  "latest"); `exchange_timestamp` = venue time. There is no server-stamp option and no `per_worker` mode. The stamp
  moved on trades / `perps_liquidity` at the deploy of the shared writer, so do not compare `timestamp` across it.
- **DEDUP keys** above; `trades` needs `trade_id` in the key and never NULL (the writer substitutes `rx-...`); replays
  with a fresh stamp are dropped by the writer's replay guard (`seed_seen_trades`).
- **Hyperliquid** is stored as `*-USDC-PERP` (cryptofeed says `-USD-PERP`, which elsewhere means inverse;
  `Venue.aliases` maps it).
- **Binance and Bybit are WebSocket only** (REST is blocked from this host: HTTP 451 / 403): `src/binance_ws.py` and
  `src/bybit_ws.py` are cryptofeed subclasses with static symbol lists; Binance has only 20 levels, so deeper depth
  buckets are lower bounds.
- **Period views write closed buckets only**; poll views with `qdb_feed.feed_query` (never push or TDS them).
- **Live tables**: `qdb_live.tds_table` (whole table, Java TDS), `push_table` (recent rows), `qdb_feed` (views);
  `history_seconds` below the table's TTL; the TDS needs the current `qdb.pubsub` plugin. TDS watermark =
  min(now - settle, newest pushed stamp + 1): W = now alone made in-flight rows late on every commit.
  Rows a TTL drop removes after publication read as null rows (`missing_rows`): formulas over array / object
  columns of a TDS table must be null-safe (`orderbooks_live.py`).
