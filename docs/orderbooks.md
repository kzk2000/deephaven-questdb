# Orderbooks

## Data format

`orderbooks` stores one book snapshot per row, with the levels as QuestDB `DOUBLE[][]` arrays, best level first:

```
bids: [[50000.0, 49999.0, 49998.0], [1.5, 2.0, 1.0]]     -- [[prices...], [sizes...]]
asks: [[50001.0, 50002.0, 50003.0], [1.2, 0.8, 2.5]]
```

- Top 20 levels by default (`books.depth` in `config/feeds.yaml`), at most one row per symbol per `books.interval_ms`
  (50 ms); the latest state is always written.
- Spot books are BTC-USD from Coinbase, Bitstamp and Kraken; perp books (BTC / ETH / SOL, [perps.md](perps.md))
  have their sizes converted to base coin.
- Columns `timestamp` (writer stamp), `receipt_timestamp` and `exchange_timestamp`:
  [which timestamp for what](architecture.md#data-model). For a conflated row `receipt_timestamp` is the receipt of
  its newest update. Join trades to books on receipt time
  (`aj(trades, books, on=["exchange", "symbol", "receipt_timestamp"])` in Deephaven); QuestDB's native `ASOF JOIN`
  uses the writer stamp, which is up to one conflation interval plus the socket hop later than the receipt, so it
  can return an older book ([timestamps](../docker/ingest/README.md#timestamps)).
- 1-level quotes are a separate table, `bbo` ([perps.md](perps.md#top-of-book-bbo)). The perps liquidity metrics
  are computed at ingest from the whole in-memory book, not from these 20 stored levels.

`INGEST_ORDERBOOKS=0` (environment of the `ingest` container; also `false`, `no`, `off`) removes the `books`
channel: no `orderbooks` rows, while `perps_liquidity` is still computed and written. `make health` follows the
setting (`--orderbooks on|off|auto`). Recreate the container after changing it (`docker compose up -d ingest`).

## Retention

| Object | Partitioning | Retention |
|---|---|---|
| `orderbooks` | `PARTITION BY 5 MINUTES`, WAL | `TTL 1 HOUR`: whole partitions expire, so about 1 h 05 of raw rows |
| `orderbooks_1s` | materialized view, `SAMPLE BY 1s`, `REFRESH MANUAL PERIOD (LENGTH 5s DELAY 1s)`, triggered by the ingest | `TTL 3 DAYS` (downsampled history) |

- QuestDB's smallest TTL unit is an hour and a TTL must be a whole number of partitions.
- Period refresh: `orderbooks_1s` (and `perps_trades_10s`, `LENGTH 10s DELAY 2s`) is written once per closed period,
  so it runs about 6 s behind; read the open bucket from the base table. The delay exists because commits land up
  to ~100 ms after their timestamp. The ingest triggers the refresh after each period
  (`docker/ingest/src/schema/refresh.rs`): with `REFRESH IMMEDIATE`, QuestDB makes two empty commits on the view for
  every base commit. A late row is still merged into its closed bucket at the next refresh.
- The partition size is fixed when the table is created. To change it, stop the ingest (otherwise QuestDB
  auto-creates the table with default settings), drop `orderbooks` together with `orderbooks_1s`, set
  `QUESTDB_PARTITIONS` and start the ingest: it recreates both.

## Using the data

- Static, 1-second snapshots: `qdb.get_orderbooks(last_n=...)` (reads `orderbooks_1s`); demo
  `examples/orderbooks_static.py`.
- Live: `orderbooks_live.py` (Java TableDataService on `orderbooks`, `history_seconds=900`; see
  [Java TDS in notebooks](notebooks.md#java-tds-in-notebooks) for the null rows after a TTL drop).
