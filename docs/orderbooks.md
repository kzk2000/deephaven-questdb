# Orderbooks

## Data format

`orderbooks` stores one snapshot per row, with the book levels as QuestDB `DOUBLE[][]` arrays:

```
bids: DOUBLE[][]  -- [[prices...], [volumes...]]
asks: DOUBLE[][]  -- [[prices...], [volumes...]]
```

Example:
```
bids: [[50000.0, 49999.0, 49998.0], [1.5, 2.0, 1.0]]
asks: [[50001.0, 50002.0, 50003.0], [1.2, 0.8, 2.5]]
```

`timestamp` is stamped by the shared ingest writer when it appends the row to its single QWP
sender: `max(now_ns, previous + 1)` from one counter shared by `trades`, `orderbooks`, `bbo` and
`perps_liquidity`, so it is strictly increasing and in commit order (this is what keeps WAL commits
append-only). `receipt_timestamp` is when cryptofeed received the book (for a conflated row, its
newest update) and `exchange_timestamp` the venue's own time. Hyperliquid's 1-level top of book is
the separate table `bbo` (`bid`, `bid_size`, `ask`, `ask_size`, same three timestamps, `TTL 1 DAYS`).
Both tables are deduplicated on `(timestamp, exchange, symbol, receipt_timestamp)`.

Which to use: `timestamp` for ordering and "newest row"; `receipt_timestamp` for as-of joins with
trades (`aj(trades, books, on=["exchange", "symbol", "receipt_timestamp"])` in Deephaven) and for
freshness that must not depend on when a store-and-forward replay arrived (a replay after an
outage is stamped with its replay time as `timestamp`); `exchange_timestamp` for venue time. The
writer's stamp can be up to one conflation interval (spot `books.interval_ms`, 50 ms) plus the
socket hop later than the receipt, so QuestDB's native `ASOF JOIN` on the designated timestamp can
return an older book than the receipt join. Details and the rationale: the ingest guide
[INGEST.md](../docker/cryptofeed/INGEST.md); measurements: [performance.md](performance.md).

`INGEST_ORDERBOOKS` (environment of the `cryptofeed` container, compose default `1`): `0`, `false`,
`no` or `off` removes the `books` channel from the plan (spot workers and the perps feed write no
`orderbooks` rows; `perps_liquidity` is still computed and written). `make health` follows it
(`--orderbooks on|off|auto`: no `orderbooks` freshness checks when off). Restart cryptofeed after
changing it.

Rows are written by `QuestDBWriter.write_orderbook` (official SDK, QWP over WebSocket, numpy
arrays, top 20 levels by default). Spot books are BTC-USD from Coinbase, Bitstamp and Kraken;
perp books (BTC/ETH/SOL, see `perps.py`) have their sizes converted to base coin. Hyperliquid's
l2Book channel pushes only a few snapshots a minute, so its `bbo` channel is written to the
`bbo` table at most every 0.1 s per symbol (`bbo_interval` in `perps.py`). The perps liquidity
metrics (`perps_liquidity`) are computed at ingest from the full in-memory book, not from these
20 stored levels.

## Retention

| Object | Partitioning | Retention |
|---|---|---|
| `orderbooks` | `PARTITION BY HOUR`, WAL | `TTL 1 HOURS` |
| `orderbooks_1s` | materialized view, `SAMPLE BY 1s`, `REFRESH IMMEDIATE PERIOD (LENGTH 5s DELAY 1s)` (closed 5 s periods only, ~6 s behind) | `TTL 3 DAYS` (downsampled history) |
| `bbo` | `PARTITION BY HOUR`, WAL | `TTL 1 DAYS` |

- QuestDB's smallest TTL unit is `HOURS`, and TTL must be a multiple of the partition size, so 1 hour
  is the minimum for `orderbooks`. Because whole partitions expire, expect roughly 1-2 hours of
  raw rows.
- `orderbooks_1s` (and `perps_trades_10s`) are `REFRESH IMMEDIATE PERIOD (LENGTH 5s DELAY 1s)` / `(LENGTH 10s DELAY 2s)`
  (`PERIOD_REFRESH`; `ensure_period_refresh` compares `materialized_views()` `period_length` / `period_delay` and
  alters only when they differ). Plain `PERIOD (SAMPLE BY INTERVAL)` lost the last rows of ~1% of seconds (commits
  land up to ~100 ms after their timestamp), hence the delay; plain `IMMEDIATE` rewrote the open bucket on every
  base commit. Late rows are not lost: a row committed after the period + delay, even minutes old, is merged into the
  closed bucket within seconds (checked on 10.2.0). Because `orderbooks` / `bbo` are stamped at append time, a replay
  never reopens an `orderbooks_1s` bucket; a spool replay of `trades` after an outage still lands in
  `perps_trades_10s`. Init drops the retired `spot_trades_10s` with `DROP ... IF EXISTS`, which does not end
  subscriptions on `trades`.
- `init_questdb_tables.py` creates the table with these settings. A table created earlier with a
  different partitioning must be dropped (together with `orderbooks_1s`) and recreated. Stop
  cryptofeed first, otherwise ingest auto-creates the table with default settings.

## Using the data

- Static, 1-second snapshots: `qdb.get_orderbooks(last_n=...)` (reads `orderbooks_1s`)
- Live, ticking: `orderbooks_live.py` at the shared-script root (binds `orderbooks`; Java TableDataService; `history_seconds=900`: below the 1 hour TTL, because dropped partitions leave nothing to page).
- Static demo: `examples/orderbooks_static.py`; support code is in `lib/`.
  Personal servers expose these paths under `notebooks/shared/`; the base server
  exposes them directly under `notebooks/`. Imports such as `import qdb` stay unchanged.

## Testing

```bash
make test        # health check and row counts
make pytest
```

The integration and simulation tests write to throwaway `test_*` tables, never to `orderbooks`.
