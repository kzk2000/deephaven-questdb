# deephaven-questdb

Real-time crypto analytics stack. A Rust service (`docker/ingest`) streams trades, top of book and order books (spot:
Coinbase, Bitstamp, Kraken; perps: Deribit, OKX, Hyperliquid, Binance, Bybit) into QuestDB; Deephaven reads QuestDB as static
snapshots, pushed tables and live tables. This file keeps the invariants; detail lives in the guides
([docs/README.md](docs/README.md) is the index).

```
Exchanges -> ingest (Rust: feeds, books, ONE writer = one QWP sender, stamps rows, spool) -> QuestDB 10.3.0 :9000 (WAL tables)
QuestDB -> QWP queries :9000 (static, polled) + qdb.pubsub push :9010 -> Deephaven server-ui 43.1 (UI :10000)
Optional: portal + Traefik + oauth2-proxy (docker-compose.tenants.yml), cold tier (docker-compose.cold.yml)
```

- Services `questdb`, `ingest`, `deephaven` on network `quest_ntw`. `./data/deephaven` = `/data/storage`
  (notebooks on PYTHONPATH), `./data/questdb` = QuestDB data (gitignored).
- Host ports 9000, 9009, 9010 and 10000 are published on `127.0.0.1` only (anonymous Deephaven, unauthenticated
  REST); `BIND_ADDRESS=0.0.0.0` opens them on purpose (a single ip REPLACES localhost, so `make health` etc. fail).
  Postgres wire :8812 (admin/quest) stays published on all addresses on purpose, for external SQL tools; no client
  in this repo uses it.

## Schema (created by the ingest, `docker/ingest/src/schema/`)

All `timestamp` columns are TIMESTAMP_NS. All tables are WAL, PARTITION BY HOUR except `orderbooks` (5 MINUTES) and
`ingest_stats` (DAY). Partition size is fixed at CREATE (`QUESTDB_PARTITIONS="bbo=15 MINUTES,..."`; the ingest only
warns on a mismatch) and a TTL must be a whole number of partitions. The reference it is compared with:
`tests/reference/init_questdb_tables.py`.

| Object | Designated `timestamp` | TTL | DEDUP keys |
|---|---|---|---|
| `trades` | shared writer's stamp | 3 DAYS | `timestamp, exchange, symbol, trade_id` |
| `orderbooks` (`bids`/`asks` `DOUBLE[][]`) | writer stamp | 1 HOUR (keeps ~1 h 05) | `timestamp, exchange, symbol, receipt_timestamp` |
| `bbo` (top of book: Coinbase, Kraken, Hyperliquid) | writer stamp | 1 DAY | same as orderbooks |
| `perps_liquidity` | writer stamp | 3 DAYS | same as orderbooks |
| `ingest_stats` | the ingest (time written) | 30 DAYS | none |
| views `orderbooks_1s` (5 s period), `perps_trades_10s` (10 s period + 2 s delay), `perps_liquidity_1m` (every 5 s); SQL view `ingest_health` | sampled | 3 / 2 / 3 DAYS | none |

`QUESTDB_RETENTION` defaults to 3 DAYS. The ingest ALTERs a live table only when its state differs. QuestDB 10.3.0:
`REFRESH EVERY` minimum is 1m; views cannot contain LIMIT or nested window functions.

## Key files

- `Makefile` (no `start`: `make build && make up`, or `make rebuild`), `scripts/health_check.py` (`make health`),
  backup / restore, CI, upgrade runbook: [docs/operations.md](docs/operations.md).
- `config/`: `feeds.yaml` (what is ingested) and `exchanges/<name>.yaml` (how each exchange works), mounted read-only
  at `/config`; read by the ingest and by `notebooks/lib/feeds_config.py` (notebooks, `scripts/health_check.py`).
  Add a ticker or exchange there, never in code (README "Configuration").
- `docker/ingest/` (Rust: `config` -> `venues/<name>` + `transport` -> `book` / `derive` -> `writer` (the one QWP
  sender, stamps rows, spool) + `schema`, `stats`): [README](docker/ingest/README.md) (timestamps, delivery
  guarantees, spool, env vars, troubleshooting), [docs/perps.md](docs/perps.md).
- `docker/questdb/plugin/` (`qdb.pubsub` push on :9010, `qdb.acl`, `qdb.tier`): [README](docker/questdb/plugin/README.md);
  storage policies and cold tier (both OFF by default): `docker/questdb/STORAGE_POLICY.md`, `COLD_STORAGE.md`.
- `docker/deephaven/plugin/` (`common` / `push` / `tds` jars): [README](docker/deephaven/plugin/README.md).
- `data/deephaven/notebooks/` (`lib/qdb.py` static reads, `qdb_live.py` push + TDS, `qdb_feed.py` polled views,
  dashboards): [docs/notebooks.md](docs/notebooks.md).
- `docker/portal/` (multi-tenant mode: SSO, a Deephaven container per user, apps, Claude/MCP):
  [README](docker/portal/README.md). It cannot run together with the base stack (same subnet and host ports).
- Tests: `make test-ingest` (Rust), `make pytest` (`tests/notebooks`, `tests/ops`, `tests/reference`), portal
  `python -m unittest discover -s docker/portal/test` (no Docker), Java `docker/deephaven/plugin/tds/test.sh`,
  disposable end-to-end stack `docker/e2e/`.
- Measured numbers: [docs/performance.md](docs/performance.md); architecture: [docs/architecture.md](docs/architecture.md);
  open work: [docs/ROADMAP.md](docs/ROADMAP.md).
- Ruff: line length 100, target py312 (the oldest Python the notebook libs must run on; Deephaven 43.1 ships 3.14),
  double quotes. Pytest testpaths `tests`. Rust: clippy `-D warnings`, `cargo deny` (permissive licences only).

## How to run

- First run: `make rebuild`, wait ~30 s, `make test`. Deephaven http://localhost:10000, QuestDB http://localhost:9000.
- Routine update: `make build && make up` (`make rebuild` and `make clean` delete the ingest spool volume).
- Wrong timestamp type on tables: `make build_with_drop`. Format: `make format`. Tests: `make pytest` (unit), `make test-ingest` (Rust);
  `docker/ingest/tests/integration.py` and `docker/e2e/` need a disposable QuestDB and refuse the live ports.
  `make check-config` validates `config/` before an ingest restart.
- Upgrading QuestDB or Deephaven: follow the runbook in [docs/operations.md](docs/operations.md). Verify on a
  disposable container, never the live stack (the writing test scripts refuse the default ports unless
  `QDB_TEST_ALLOW_DEFAULT_PORTS=1`), and diff QuestDB's `SecurityContext.java`: a new read-type `authorize*` must be
  overridden in `AclSecurityContext` or it bypasses grants.

## Invariants

- **DH editor overwrites files**: closing a notebook in the Deephaven UI writes its (possibly stale) editor buffer
  back to `data/deephaven/notebooks/`. Close files in the UI before editing them from outside; re-check `git diff`.
- **Tests are isolated**: the ingest integration script and the e2e scripts run against a disposable QuestDB (they
  truncate and kill it) and refuse the live ports; never point a test at live `trades` / `orderbooks`.
- **Never ALTER without need**: every ALTER (even a no-op `SET TTL`) ends all push subscriptions on that table.
- **TIMESTAMP_NS**: tables must be nanosecond; if ingest writes beat the DDL QuestDB auto-creates microsecond
  tables (the ingest creates them before it accepts a row and does not start on another type). Deephaven rejects MICROSECOND, so static loads go
  through `qdb.to_table()`.
- `amount` of the venues is stored as `size`, in base coin.
- **Which timestamp for what** (same on trades, orderbooks, bbo, perps_liquidity; the ingest's one writer stamps
  `max(now_ns, previous + 1)`): `timestamp` = writer stamp, strictly increasing, commit order (freshness, ordering,
  Deephaven TDS settle 0); `receipt_timestamp` = when the ingest received it (as-of joins, latency, replay-independent
  "latest"); `exchange_timestamp` = venue time. There is no server-stamp option and no `per_worker` mode. The stamp
  moved on trades / `perps_liquidity` at the deploy of the shared writer (2026-12), so do not compare `timestamp`
  across it.
- **DEDUP keys** above; `trades` needs `trade_id` in the key and never NULL (the writer substitutes `rx-...`); replays
  with a fresh stamp are dropped by the writer's replay guard (seeded from the stored trades at start).
- **Hyperliquid** is stored as `*-USDC-PERP` (the venue says `-USD-PERP`, which elsewhere means inverse;
  the symbol rule of `config/exchanges/hyperliquid.yaml` maps it).
- **Binance and Bybit are WebSocket only** (REST is blocked from this host: HTTP 451 / 403): their
  symbol lists are static in `config/feeds.yaml`; Binance has only 20 levels, so deeper depth
  buckets are lower bounds.
- **Views are `REFRESH MANUAL`; the ingest triggers them** (`schema/refresh.rs`; no ingest = no refresh). The two
  period views write closed buckets only: a reader needing the open bucket takes it
  from the base table; late rows are still merged into closed buckets. Poll views with `qdb_feed.feed_query` (never
  push or TDS them).
- **Live tables**: `qdb_live.tds_table` (whole table, Java TDS), `push_table` (recent rows), `qdb_feed` (views);
  `history_seconds` below the table's TTL; the TDS needs the current `qdb.pubsub` plugin. TDS watermark =
  min(now - settle, newest pushed stamp + 1): W = now alone made in-flight rows late on every commit.
  Rows a TTL drop removes after publication read as null rows (`missing_rows`): formulas over array / object
  columns of a TDS table must be null-safe (`orderbooks_live.py`).
- **Storage policies and the cold tier are off by default**: no table has a policy and `QDB_TIER_ENABLED` is set
  only in `docker-compose.cold.yml`. `QUESTDB_FLAVOR=stock` builds the released QuestDB without the source patches.
