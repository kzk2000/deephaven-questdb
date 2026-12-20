# Perpetual futures, liquidity metrics and top of book

Code: `docker/ingest/src/derive/` (`convert.rs` size conversion, `liquidity.rs` liquidity metrics, `bbo.rs`),
`src/venues/<name>/` (one adapter per venue), the symbols and contract facts in `config/exchanges/<name>.yaml` and
`config/feeds.yaml`. Perps are ordinary venues of the ingest: no separate process. The liquidity metrics are checked against frozen
values (`docker/ingest/tests/golden/liquidity.json`, `tests/liquidity_golden.rs`). Ingest in general:
[docker/ingest/README.md](../docker/ingest/README.md).

## Instruments and size columns

BTC, ETH and SOL perps (SOL linear only, on all 5 venues): linear (`BTC-USDT-PERP`, `BTC-USDC-PERP`) and inverse
(`BTC-USD-PERP`), from Deribit, OKX, Hyperliquid, Binance (`BINANCE_FUTURES`, USDT-M only; COIN-M and USDC perps
are deliberately not subscribed) and Bybit. They share the spot `trades` / `orderbooks` tables.

- `size` is always base coin. `trades` also has `size_native` + `size_unit` (BASE / USD / CONTRACTS),
  `contract_size` (1 for spot; coin or USD per contract), `contract_type` (spot / linear / inverse) and
  `notional_usd`, so `SUM(notional_usd)` is valid across every row. Inverse size = USD notional / price.
- Venues differ: Deribit inverse is USD, OKX is contracts (`ctVal` read from its instrument list), Bybit inverse
  is USD, Binance USDT-M is base coin.
- **Hyperliquid** is stored as `BTC-USDC-PERP` / `ETH-USDC-PERP` / `SOL-USDC-PERP`. The venue says `BTC` (and
  `-USD-PERP` elsewhere means inverse); the symbol rule of `config/exchanges/hyperliquid.yaml` maps the stored name
  and says contract linear, unit base coin, never inferred from the suffix.
- Which venues and symbols run is `config/feeds.yaml`; a venue or symbol that fails or is refused is retried alone
  and shows in `ingest_health` (`state`, `detail`). With `INGEST_ORDERBOOKS=0` no `orderbooks` rows are written but
  liquidity is still computed and written.

## Binance and Bybit: WebSocket only

From this host `fapi/dapi.binance.com` REST returns HTTP 451 and `api.bybit.com` REST 403, but the venues'
WebSocket hosts are reachable.

- Bybit: the symbols are the static list in `config/feeds.yaml` (no REST instrument call) and the book is
  `orderbook.1000` (1000 levels per side). Verified live (undated): inverse sizes are
  USD contracts, `notional_usd == size*price` on every row, reach ~22 bps BTC-USDT / ~180 bps BTC-USD (SOL:
  linear USDT only).
- Binance USD-M: static BTCUSDT/ETHUSDT/SOLUSDT list, `aggTrade` trades and the partial book stream
  `<symbol>@depth20@100ms` (an incremental book needs a REST snapshot, which is blocked). Two routes
  (`/public` for quotes and depth, `/market` for trades): the wrong route accepts a subscription and stays silent. Only 20 levels, so reach is ~0.35 bps BTC / ~0.8 bps ETH and every depth
  bucket from 1 bp up is a lower bound (shown as such); trades are complete (base-coin sizes,
  `notional_usd == size*price` verified live).

## Liquidity metrics (`perps_liquidity`, view `perps_liquidity_1m`)

One row per instrument per ~1 s, computed at ingest from the *whole* in-memory book (`derive/liquidity.rs`),
because the stored `orderbooks` top-20 reach only 0.4-4.7 bps from mid; the row goes through the writer like every other.

- Timestamps: `timestamp` = the writer's stamp; `receipt_timestamp` = receipt of the newest book update the
  row was computed from (Hyperliquid: raw or `nSigFigs` aggregated book, whichever is newer);
  `exchange_timestamp` = venue time ([timestamps](../docker/ingest/README.md#timestamps)). Rows older than the shared
  writer (2026-12, [why](performance.md#write-amplification-why-one-writer-hour-partitions-and-period-views)) carry
  the venue's book time in `timestamp`: do not compare across it; `exchange_timestamp` / `receipt_timestamp` are NULL there.
- Columns: mid, best_bid/ask, spread_bps, bid/ask_levels, `bid_reach_bps` / `ask_reach_bps` (coverage),
  `bid_usd_{1,2,3,5,10,25,50,100}bp` / `ask_usd_...` (USD resting within N bps of mid, cumulative),
  `buy/sell_slip_bps_{10k,50k,100k,250k,500k,1m,5m}` (market order walk vs mid; NULL = the published book cannot
  fill it).
- Venues publish different amounts: Deribit the whole book, OKX 400 levels per side (reach ~6 bps BTC-USDT, ~18
  BTC-USD, ~16 ETH-USDT, ~40 ETH-USD; already at its WebSocket maximum), Hyperliquid 20 levels (~2.4 bps BTC) at
  only ~10 updates/min. A bucket wider than a venue's reach is a lower bound: always compare against
  `*_reach_bps`.
- Hyperliquid's raw 20-level book is extended with its WebSocket `nSigFigs=4/3` aggregated books
  (the pipeline's aggregated books, depth out to ~230 bps BTC; bucket-edge approximation, so those buckets are lower
  bounds). `bid/ask_reach_bps` deliberately stays the exact raw-book reach (~2.4 bps BTC / ~7.8 bps ETH), and
  every wider bucket shows as a lower bound.

## Top of book (`bbo`)

One table for every 1-level quote: Hyperliquid perps and the spot Coinbase / Kraken tickers (the `bbo` channel
of `config/feeds.yaml`).

- Columns: timestamp, exchange, symbol, bid, bid_size, ask, ask_size, exchange_timestamp, receipt_timestamp
  (partitioning, TTL, DEDUP: [data model](architecture.md#data-model)).
- Hyperliquid's l2Book channel pushes only a few snapshots a minute, so its top of book is written from the `bbo`
  channel at most every 0.1 s per symbol (`bbo: {conflate_ms: 100}` in `config/feeds.yaml`): a trailing write keeps the latest update of each
  window. Spot quotes are written on every change (`bbo.conflate_ms: 0`); unchanged quotes are skipped.
- Subscribe with `symbols=` (the crossarb dashboard filters to its perp symbols, `crossarb_lib.bbo_symbols`).
- `orderbooks` holds only the full books (20 levels). Consumers wanting Hyperliquid's freshest top of book read
  both (the crossarb dashboard merges the two push subscriptions, newest `receipt_timestamp` per venue wins, so
  frame ties and spool replays cannot pick an older quote).

## Views over perps data

`perps_trades_10s` (closed 10 s buckets; the dashboard's windows UNION the newest three 10 s buckets from
`trades`) and `perps_liquidity_1m`; compute belongs in these QuestDB views, read by `qdb_feed.feed_query`
([notebooks.md](notebooks.md)). The dashboard reads spot prices from raw `trades`.
