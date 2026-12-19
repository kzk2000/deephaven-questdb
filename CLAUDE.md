# deephaven-questdb

Real-time crypto analytics stack. Cryptofeed streams trades, top of book and order books (spot: Coinbase, Bitstamp,
Kraken; perps: Deribit, OKX, Hyperliquid, Binance, Bybit) into QuestDB; Deephaven reads QuestDB as static
snapshots, pushed tables and live tables. This file keeps the invariants; detail lives in the guides
([docs/README.md](docs/README.md) is the index).

```
Exchanges -> cryptofeed workers -> shared writer (one QWP sender, stamps rows) -> QuestDB 10.3.0 :9000 (WAL tables)
QuestDB -> QWP queries :9000 (static, polled) + qdb.pubsub push :9010 -> Deephaven server-ui 43.1 (UI :10000)
Optional: portal + Traefik + oauth2-proxy (docker-compose.tenants.yml), cold tier (docker-compose.cold.yml)
```

- Services `questdb`, `cryptofeed`, `deephaven` on network `quest_ntw`. `./data/deephaven` = `/data/storage`
  (notebooks on PYTHONPATH), `./data/questdb` = QuestDB data (gitignored).
- Host ports 9000, 9009, 9010 and 10000 are published on `127.0.0.1` only (anonymous Deephaven, unauthenticated
  REST); `BIND_ADDRESS=0.0.0.0` opens them on purpose (a single ip REPLACES localhost, so `make health` etc. fail).
  Postgres wire :8812 (admin/quest) stays published on all addresses on purpose, for external SQL tools; no client
  in this repo uses it.

## Schema (`docker/cryptofeed/src/init_questdb_tables.py`)

All `timestamp` columns are TIMESTAMP_NS. All tables are WAL, PARTITION BY HOUR except `orderbooks` (5 MINUTES) and
`ingest_stats` (DAY). Partition size is fixed at CREATE (`QUESTDB_PARTITIONS="bbo=15 MINUTES,..."`; init only warns
on a mismatch) and a TTL must be a whole number of partitions (`check_partitions`).

| Object | Designated `timestamp` | TTL | DEDUP keys |
|---|---|---|---|
| `trades` | shared writer's stamp | 3 DAYS | `timestamp, exchange, symbol, trade_id` |
| `orderbooks` (`bids`/`asks` `DOUBLE[][]`) | writer stamp | 1 HOUR (keeps ~1 h 05) | `timestamp, exchange, symbol, receipt_timestamp` |
| `bbo` (top of book: Coinbase, Kraken, Hyperliquid) | writer stamp | 1 DAY | same as orderbooks |
| `perps_liquidity` | writer stamp | 3 DAYS | same as orderbooks |
| `ingest_stats` | cryptofeed worker | 30 DAYS | none |
| views `orderbooks_1s` (5 s period), `perps_trades_10s` (10 s period + 2 s delay), `perps_liquidity_1m`; SQL view `ingest_health` | sampled | 3 / 2 / 3 DAYS | none |

`QUESTDB_RETENTION` defaults to 3 DAYS. Init ALTERs a live table only when its state differs. QuestDB 10.3.0:
`REFRESH EVERY` minimum is 1m; views cannot contain LIMIT or nested window functions.

## Key files

- `Makefile` (no `start`: `make build && make up`, or `make rebuild`), `scripts/health_check.py` (`make health`),
  backup / restore, CI, upgrade runbook: [docs/operations.md](docs/operations.md).
- `config/`: `feeds.yaml` (what is ingested) and `exchanges/<name>.yaml` (how each exchange works: limits, symbol
  rules, names, colours, fees), mounted read-only at `/config`; read by `data/deephaven/notebooks/lib/feeds_config.py`
  (notebooks, dashboards, `scripts/health_check.py`), invalid / valid examples in `config/testdata/`. Add a ticker or
  exchange there, never in code (README "Configuration").
- `docker/cryptofeed/`: `feeds.yaml` (the Python ingest's own copy until it is removed) -> `src/ingest/supervisor.py` (init tables, plan, restart children) ->
  `worker.py` (uvloop shards) + `shared_writer.py` / `writer_channel.py` (the one writer) + `handlers.py`,
  `stats.py`; `src/questdb_writer.py` (`QuestDBWriter`, questdb SDK pinned 6.1.0); `src/perps*.py`, `liquidity.py`;
  `src/coinbase.py` overwrites cryptofeed's (no-auth hack, guarded by the 3.0.1 pin).
  [INGEST.md](docker/cryptofeed/INGEST.md) (protocol, acks, guards, env vars), [docs/perps.md](docs/perps.md).
- `docker/questdb/plugin/` (`qdb.pubsub` push on :9010, `qdb.acl`, `qdb.tier`): [README](docker/questdb/plugin/README.md);
  storage policies and cold tier (both OFF by default): `docker/questdb/STORAGE_POLICY.md`, `COLD_STORAGE.md`.
- `docker/deephaven/plugin/` (`common` / `push` / `tds` jars): [README](docker/deephaven/plugin/README.md).
- `data/deephaven/notebooks/` (`lib/qdb.py` static reads, `qdb_live.py` push + TDS, `qdb_feed.py` polled views,
  dashboards): [docs/notebooks.md](docs/notebooks.md).
- `docker/portal/` (multi-tenant mode: SSO, a Deephaven container per user, apps, Claude/MCP):
  [README](docker/portal/README.md). It cannot run together with the base stack (same subnet and host ports).
- Tests: `docker/cryptofeed/tests/` ([README](docker/cryptofeed/tests/README.md)), `tests/ops`, portal
  `python -m unittest discover -s docker/portal/test` (no Docker), Java `docker/deephaven/plugin/tds/test.sh`,
  disposable end-to-end stack `docker/e2e/`.
- Measured numbers: [docs/performance.md](docs/performance.md); architecture: [docs/architecture.md](docs/architecture.md);
  open work: [docs/ROADMAP.md](docs/ROADMAP.md).
- Ruff: line length 100, target py312 (the oldest Python the notebook libs must run on; Deephaven 43.1 ships 3.14,
  cryptofeed runs 3.13), double quotes. Pytest testpaths `docker/cryptofeed/tests`.

## How to run

- First run: `make rebuild`, wait ~30 s, `make test`. Deephaven http://localhost:10000, QuestDB http://localhost:9000.
- Routine update: `make build && make up` (`make rebuild` and `make clean` delete the ingest spool volume).
- Wrong timestamp type on tables: `make build_with_drop`. Format: `make format`. Tests: `make pytest` (unit);
  `make pytest-integration` needs a disposable QuestDB (`QUESTDB_TEST_PORT`) and refuses the live ports.
- Upgrading QuestDB or Deephaven: follow the runbook in [docs/operations.md](docs/operations.md). Verify on a
  disposable container, never the live stack (the writing test scripts refuse the default ports unless
  `QDB_TEST_ALLOW_DEFAULT_PORTS=1`), and diff QuestDB's `SecurityContext.java`: a new read-type `authorize*` must be
  overridden in `AclSecurityContext` or it bypasses grants.

## Invariants

- **DH editor overwrites files**: closing a notebook in the Deephaven UI writes its (possibly stale) editor buffer
  back to `data/deephaven/notebooks/`. Close files in the UI before editing them from outside; re-check `git diff`.
- **Tests are isolated**: `docker/cryptofeed/tests` write to throwaway `test_*` tables, never to live `trades` /
  `orderbooks`. Never call `init_tables()` against live tables from tests (use `ensure_trades_table(..., table=<test_*>)`).
- **Never ALTER without need**: every ALTER (even a no-op `SET TTL`) ends all push subscriptions on that table.
- **TIMESTAMP_NS**: tables must be nanosecond; if ingest writes beat the DDL QuestDB auto-creates microsecond
  tables (init uses `IF NOT EXISTS`, a sleep and a schema check). Deephaven rejects MICROSECOND, so static loads go
  through `qdb.to_table()`.
- `amount` of cryptofeed is stored as `size`.
- **Which timestamp for what** (same on trades, orderbooks, bbo, perps_liquidity; one shared writer stamps
  `max(now_ns, previous + 1)`): `timestamp` = writer stamp, strictly increasing, commit order (freshness, ordering,
  Deephaven TDS settle 0); `receipt_timestamp` = when cryptofeed received it (as-of joins, latency, replay-independent
  "latest"); `exchange_timestamp` = venue time. There is no server-stamp option and no `per_worker` mode. The stamp
  moved on trades / `perps_liquidity` at the deploy of the shared writer (2026-12), so do not compare `timestamp`
  across it.
- **DEDUP keys** above; `trades` needs `trade_id` in the key and never NULL (the writer substitutes `rx-...`); replays
  with a fresh stamp are dropped by the writer's replay guard (`seed_seen_trades`).
- **Hyperliquid** is stored as `*-USDC-PERP` (cryptofeed says `-USD-PERP`, which elsewhere means inverse;
  `Venue.aliases` maps it).
- **Binance and Bybit are WebSocket only** (REST is blocked from this host: HTTP 451 / 403): `src/binance_ws.py` and
  `src/bybit_ws.py` are cryptofeed subclasses with static symbol lists; Binance has only 20 levels, so deeper depth
  buckets are lower bounds.
- **Period views write closed buckets only** (`REFRESH IMMEDIATE PERIOD`): a reader needing the open bucket takes it
  from the base table; late rows are still merged into closed buckets. Poll views with `qdb_feed.feed_query` (never
  push or TDS them).
- **Live tables**: `qdb_live.tds_table` (whole table, Java TDS), `push_table` (recent rows), `qdb_feed` (views);
  `history_seconds` below the table's TTL; the TDS needs the current `qdb.pubsub` plugin. TDS watermark =
  min(now - settle, newest pushed stamp + 1): W = now alone made in-flight rows late on every commit.
  Rows a TTL drop removes after publication read as null rows (`missing_rows`): formulas over array / object
  columns of a TDS table must be null-safe (`orderbooks_live.py`).
- **Storage policies and the cold tier are off by default**: no table has a policy and `QDB_TIER_ENABLED` is set
  only in `docker-compose.cold.yml`. `QUESTDB_FLAVOR=stock` builds the released QuestDB without the source patches.
