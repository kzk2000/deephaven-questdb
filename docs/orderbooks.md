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

`timestamp` is assigned by QuestDB when the row arrives (QWP `at=ServerTimestamp`), not by
cryptofeed: with several writers committing every flush, client stamps interleave and nearly every
commit became an out-of-order merge of a large partition. The client's own receipt time is
`receipt_timestamp`, the venue's `exchange_timestamp`. Hyperliquid's 1-level top of book is the
separate table `bbo` (`bid`, `bid_size`, `ask`, `ask_size`, same three timestamps, `TTL 1 DAYS`).

Caveats of server stamps: rows of one frame share a `timestamp` (several books of a symbol can tie,
up to ~95 ms apart in receipt time), so `orderbooks_1s` (`last(bids)`), `LATEST ON timestamp` and
a `last_by` can return an older book of that frame; order by `receipt_timestamp` where it matters
(the crossarb dashboard does). A store-and-forward replay after an outage is stamped with its
arrival time, so freshness checks must use `receipt_timestamp`, not `timestamp`.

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
| `orderbooks_1s` | materialized view, `SAMPLE BY 1s`, `REFRESH IMMEDIATE PERIOD (LENGTH 5s DELAY 1s)` (closed 5 s periods only, ~6 s behind) | kept (downsampled history) |
| `bbo` | `PARTITION BY HOUR`, WAL | `TTL 1 DAYS` |

- QuestDB's smallest TTL unit is `HOURS`, and TTL must be a multiple of the partition size, so 1 hour
  is the minimum for `orderbooks`. Because whole partitions expire, expect roughly 1-2 hours of
  raw rows.
- `init_questdb_tables.py` creates the table with these settings. A table created earlier with a
  different partitioning must be dropped (together with `orderbooks_1s`) and recreated. Stop
  cryptofeed first, otherwise ingest auto-creates the table with default settings.

## Using the data

- Static, 1-second snapshots: `qdb.get_orderbooks(last_n=...)` (reads `orderbooks_1s`)
- Live, ticking: `orderbooks_live_via_questdb_wal.py` at the shared-script root (binds `orderbooks`).
- Static demo: `examples/orderbooks_static.py`; support code is in `lib/`.
  Personal servers expose these paths under `notebooks/shared/`; the base server
  exposes them directly under `notebooks/`. Imports such as `import qdb` stay unchanged.

## Testing

```bash
make test        # health check and row counts
make pytest
```

The integration and simulation tests write to throwaway `test_*` tables, never to `orderbooks`.
