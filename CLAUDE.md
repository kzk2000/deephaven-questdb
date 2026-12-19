# deephaven-questdb

Real-time crypto analytics stack. A Rust service (`docker/ingest`) streams trades, top of book and order books (spot:
Coinbase, Bitstamp, Kraken; perps: Deribit, OKX, Hyperliquid, Binance, Bybit) from the exchange WebSockets into
QuestDB. Deephaven reads QuestDB as static snapshots, pushed tables and live tables. Detail lives in the guides linked
below: this file keeps the invariants.

## Architecture

```
Exchanges -> ingest (Rust: feeds, books, ONE writer = one QWP sender that stamps rows, spool) -> QuestDB 10.3.0 :9000 (WAL tables)
QuestDB -> QWP queries :9000 (static, polled) + qdb.pubsub push :9010 -> Deephaven server-ui 43.1 (UI :10000)
Optional: portal + Traefik + oauth2-proxy (docker-compose.tenants.yml), cold tier (docker-compose.cold.yml)
```

Host ports: 9000, 9009, 9010 and Deephaven 10000 are published on `127.0.0.1` only (anonymous Deephaven and
unauthenticated REST); `BIND_ADDRESS=0.0.0.0` opens them on purpose (a single ip REPLACES localhost, so `make health` etc. fail). Postgres wire :8812
stays exposed on all addresses by QuestDB (admin/quest), kept on purpose for external SQL tools and future services; no client in this repo uses it today. Services `deephaven`,
`questdb`, `ingest` on network `quest_ntw`; limits, JVM options and QuestDB env: [docs/operations.md](docs/operations.md).
`./data/deephaven` = `/data/storage` (notebooks on PYTHONPATH), `./data/questdb` = QuestDB data (gitignored).

## Schema

Created and kept by the ingest at every start (`docker/ingest/src/schema/`; the reference it is compared with:
`tests/reference/init_questdb_tables.py`). All `timestamp` columns are TIMESTAMP_NS. All tables are WAL, PARTITION BY HOUR except `orderbooks` (5 MINUTES: TTL 1 HOUR
keeps ~1 h 05, drops 5 min at a time) and `ingest_stats` (DAY): defaults of the ingest, per table
`QUESTDB_PARTITIONS="bbo=15 MINUTES,..."` (10.3.0: 5/10/15/20/30 MINUTES; fixed at CREATE, the ingest only warns on a mismatch;
TTL must be a whole number of partitions). Sub-hour partitions measured no better or worse on write
amp / CPU / latency (2026-12-14 A/B, `docs/performance.md`), so the other tables stay HOUR (fewer files).

| Object | Designated `timestamp` | TTL | DEDUP keys |
|---|---|---|---|
| `trades` | writer's stamp | 3 DAYS | `timestamp, exchange, symbol, trade_id` |
| `orderbooks` (`bids`/`asks` `DOUBLE[][]`) | writer stamp | 1 HOURS | `timestamp, exchange, symbol, receipt_timestamp` |
| `bbo` (top of book, spot + Hyperliquid) | writer stamp | 1 DAY | same as orderbooks |
| `perps_liquidity` | writer stamp | 3 DAYS | same as orderbooks |
| `ingest_stats` | the ingest (time written) | 30 DAYS | none |
| views `orderbooks_1s` (5 s period), `perps_trades_10s` (10 s period + 2 s delay), `perps_liquidity_1m`, `ingest_health` | sampled | 3 / 2 / 3 DAYS, SQL view | none |

`QUESTDB_RETENTION` defaults to 3 DAYS; the ingest ALTERs a live table once when its TTL differs (each ALTER ends push
subscriptions on that table, so it alters only when state differs). Views `orderbooks_1s` / `perps_trades_10s` write
CLOSED periods only (`REFRESH IMMEDIATE PERIOD`): a reader needing the open bucket takes it from the base table; late
rows are still merged into closed buckets. 10.2.0 and 10.3.0: `REFRESH EVERY` minimum is 1m, views cannot contain
LIMIT or nested window functions. `ingest_stats` is the only DAY table. Per-table notes:
[docs/orderbooks.md](docs/orderbooks.md), [docs/perps.md](docs/perps.md).

## Key files

- `Makefile` (no `start`: `make build && make up`, or `make rebuild`), `scripts/health_check.py` (`make health`),
  backup / restore, CI, upgrade runbook, the switch from the Python ingest: [docs/operations.md](docs/operations.md).
- `config/`: `feeds.yaml` (what is ingested) and `exchanges/<name>.yaml` (how each exchange works: limits, symbol
  rules, names, colours, fees), mounted read-only at `/config`; read by the ingest and by
  `data/deephaven/notebooks/lib/feeds_config.py` (notebooks, dashboards, `scripts/health_check.py`), invalid / valid
  examples in `config/testdata/`. Add a ticker or exchange there, never in code (README "Configuration").
- `docker/ingest/` (Rust, one crate: `config` -> `venues/<name>` + `transport` -> `book` / `derive` -> `writer`
  (the one QWP sender, stamps rows, spool) + `schema`, `stats`): what it does, timestamps, delivery guarantees, spool,
  environment variables, troubleshooting: [README](docker/ingest/README.md); measurements [WRITER.md](docker/ingest/WRITER.md),
  [BOOK.md](docker/ingest/BOOK.md); perps, liquidity, bbo, venues: [docs/perps.md](docs/perps.md).
- `docker/questdb/plugin/` (`qdb.pubsub` push on :9010, `qdb.acl`, `qdb.tier`): [README](docker/questdb/plugin/README.md);
  storage policies and cold tier: `docker/questdb/STORAGE_POLICY.md`, `COLD_STORAGE.md`.
- `docker/deephaven/plugin/` (`common` / `push` / `tds` jars; `QuestDb.blink/ring/appendOnly`, Java TableDataService):
  [README](docker/deephaven/plugin/README.md).
- `data/deephaven/notebooks/` (`lib/qdb.py` QWP static reads, `qdb_live.py` push + TDS, `qdb_feed.py` polled views,
  dashboards): [docs/notebooks.md](docs/notebooks.md).
- `docker/portal/` (multi-tenant mode: SSO, per-user servers, apps, Claude/MCP): [README](docker/portal/README.md).
- Tests: Rust `make test-ingest` (`docker/ingest/tests`, README there), Python `make pytest` (`tests/notebooks`,
  `tests/ops`, `tests/reference`), portal `python -m unittest discover -s docker/portal/test`, Java
  `docker/deephaven/plugin/tds/test.sh`, disposable end-to-end stack `docker/e2e/`.
- Docs index: [docs/README.md](docs/README.md); measured numbers: [docs/performance.md](docs/performance.md); status,
  roadmap, retired code: [docs/ROADMAP.md](docs/ROADMAP.md), [docs/history/README.md](docs/history/README.md).
- Ruff: line length 100, target py312 (the oldest Python the notebook libs must run on; Deephaven 43.1 ships 3.14),
  double quotes. Pytest testpaths `tests`. Rust: `cargo fmt`, clippy with `-D warnings`, `cargo deny` (permissive
  licences only), toolchain image pinned in the Makefile (`RUST_IMAGE`), CI and `docker/ingest/Dockerfile`.

## Optional modes

- Storage policies (`TO PARQUET`) and the cold tier (`TO REMOTE`, `make cold-up`) are OFF by default: no table has a
  policy and `QDB_TIER_ENABLED` is set only in `docker-compose.cold.yml` (`docker/questdb/STORAGE_POLICY.md`,
  `COLD_STORAGE.md`). `QUESTDB_FLAVOR=stock` builds the released image without the source patches.
- Multi-tenant mode (`docker-compose.tenants.yml`, `make tenants-up`, `docker/portal/setup.sh`): Traefik +
  oauth2-proxy + OIDC, one Deephaven container per user, QuestDB ACLs from IdP groups `qdb-<g>`, published apps,
  Claude chat and MCP; the ingest gets an admin token (`.env` `INGEST_TOKEN`) because it creates the tables. It cannot
  run together with the base stack (same subnet and host ports): see the portal README. Portal tests need no Docker.

## Upgrading QuestDB or Deephaven (runbook; steps in [docs/operations.md](docs/operations.md))

1. Bump the version ARGs (`QUESTDB_VERSION`, `DEEPHAVEN_IMAGE`, `QDB_CLIENT_VERSION`, `PYDEEPHAVEN_VERSION`, JDK images, IDE patch)
   and, for QuestDB, the `questdb-rs` version of `docker/ingest/Cargo.toml` (it speaks the server's QWP).
2. `docker compose build questdb deephaven ingest`; a compile error = a moved internal API (each plugin README lists them).
3. Diff QuestDB's `/docker-entrypoint.sh` JVM flags and `SecurityContext.java` (new read-type `authorize*` -> override in `AclSecurityContext`).
4. Verify on a disposable container, never the live stack (the writing test scripts refuse the default ports unless `QDB_TEST_ALLOW_DEFAULT_PORTS=1`; the ingest's `tests/integration.py` refuses them always): `verify.py`, `plugin/test/tds/`, `pubsub_checks.py`, `acl_checks.py`, `measure.sh`, the ingest integration, the portal access matrix.
5. If a QuestDB source patch no longer applies, rebase it (`questdb-patches/`, `git am`, policy and tier tests).

## How to run

- First run: `make rebuild`, wait ~30 s, `make test`. Deephaven http://localhost:10000, QuestDB http://localhost:9000.
- Wrong timestamp type on tables: `make build_with_drop` (stops the ingest, drops the tables; `make up` recreates them).
  Format: `make format`. Tests: `make pytest` (Python unit), `make test-ingest` (Rust: fmt, clippy, tests; needs no
  QuestDB). The ingest's integration script (`docker/ingest/tests/integration.py`) and `docker/e2e/` need a
  disposable QuestDB and refuse the live ports. Validate a config change with `make check-config` before restarting
  the ingest.

## Invariants

- **DH editor overwrites files**: closing a notebook in the Deephaven UI writes its (possibly stale) editor buffer
  back to `data/deephaven/notebooks/`. Close files in the UI before editing them from outside; re-check `git diff`.
- **Tests are isolated**: nothing in the repo's tests writes to the live `trades` / `orderbooks`. The ingest's
  integration script and the e2e scripts run against a disposable QuestDB (they truncate and kill it) and refuse the
  live ports. Never ALTER without need: every ALTER ends all push subscriptions on that table.
- **TIMESTAMP_NS**: tables must be nanosecond. The ingest creates every table before it accepts a row and does not
  start on a `timestamp` of another type; anything else that writes to a table that does not exist yet (a test, another
  sender) makes QuestDB auto-create a MICROSECOND table. Deephaven rejects MICROSECOND, so static loads go through
  `qdb.to_table()`.
- `amount` of the venues is stored as `size`, in base coin.
- **Which timestamp for what** (same on trades, orderbooks, bbo, perps_liquidity; the ingest's one writer stamps
  `max(now_ns, previous + 1)`): `timestamp` = writer stamp, strictly increasing, commit order (freshness, ordering,
  Deephaven TDS settle 0); `receipt_timestamp` = when the ingest received it (as-of joins, latency, replay-independent
  "latest"); `exchange_timestamp` = venue time. There is no server-stamp option. `timestamp` of `trades` /
  `perps_liquidity` is a different clock on data older than the shared writer (2026-12): do not compare across it.
  [docker/ingest/README.md](docker/ingest/README.md#timestamps).
- **DEDUP keys** above; `trades` needs `trade_id` in the key and never NULL (the ingest substitutes `rx-...`); replays
  with a fresh stamp are dropped by the writer's replay guard (seeded from the stored trades at start).
- **Hyperliquid** is stored as `*-USDC-PERP` (the venue says `-USD-PERP`, which elsewhere means inverse; the symbol
  rule in `config/exchanges/hyperliquid.yaml` maps it).
- **Binance and Bybit are WebSocket only** (REST is blocked from this host: HTTP 451 / 403); their symbol lists are
  static in `config/feeds.yaml`; Binance has only 20 levels, so deeper depth buckets are lower bounds.
- **Period views write closed buckets only**; poll views with `qdb_feed.feed_query` (never push or TDS them).
- **Live tables**: `qdb_live.tds_table` (whole table, Java TDS), `push_table` (recent rows), `qdb_feed` (views);
  `history_seconds` below the table's TTL; the TDS needs the current `qdb.pubsub` plugin. TDS watermark =
  min(now - settle, newest pushed stamp + 1): W = now alone made in-flight rows late on every commit.
  Rows a TTL drop removes after publication read as null rows (`missing_rows`): formulas over array / object
  columns of a TDS table must be null-safe (`orderbooks_live.py`).
