# Perpetual futures, liquidity metrics and top of book

Code: `docker/cryptofeed/src/perps.py` (venue specs and size conversion), `perps_feeds.py` (feed callbacks),
`liquidity.py` (liquidity metrics and `DeepBooks`), `trade_seed.py` (replay-guard seeding),
`script/cryptofeed_3_perps.py` (a third supervised process, `legacy: [perps]` in `feeds.yaml`), `bybit_ws.py`,
`binance_ws.py`, `okx_ws.py`. Ingest in general: [INGEST.md](../docker/cryptofeed/INGEST.md).

## Instruments and size columns

BTC, ETH and SOL perps (SOL linear only, on all 5 venues): linear (`BTC-USDT-PERP`, `BTC-USDC-PERP`) and inverse
(`BTC-USD-PERP`), from Deribit, OKX, Hyperliquid, Binance (`BINANCE_FUTURES`, USDT-M only; COIN-M and USDC perps
are deliberately not subscribed) and Bybit. They share the spot `trades` / `orderbooks` tables.

- `size` is always base coin. `trades` also has `size_native` + `size_unit` (BASE / USD / CONTRACTS),
  `contract_size` (1 for spot; coin or USD per contract), `contract_type` (spot / linear / inverse) and
  `notional_usd`, so `SUM(notional_usd)` is valid across every row. Inverse size = USD notional / price.
- Venues differ: Deribit inverse is USD, OKX is contracts (`ctVal` read from its instrument list), Bybit inverse
  is USD, Binance USDT-M is base coin.
- Backfilling the contract columns after adding them to an old `trades` table (one time):
  `UPDATE trades SET size_native = size, size_unit = 'BASE', contract_size = 1.0, contract_type = 'spot', notional_usd = price * size WHERE contract_size IS NULL`.
- **Hyperliquid** is stored as `BTC-USDC-PERP` / `ETH-USDC-PERP` / `SOL-USDC-PERP`. cryptofeed names them
  `-USD-PERP`, which elsewhere means inverse; `Venue.aliases` maps the stored symbol, and its size spec is base
  coin, not inferred from the suffix.
- The perps process probes every venue at start, skips unreachable ones with the reason in the log, and
  re-probes every `PERP_REPROBE_SECONDS` (600). `PERP_VENUES=deribit,okx` restricts the set (names: deribit,
  okx, binance_futures, bybit, hyperliquid). With `INGEST_ORDERBOOKS=0` it writes no `orderbooks` rows but still
  computes and writes liquidity.

## Binance and Bybit: WebSocket only

From this host `fapi/dapi.binance.com` REST returns HTTP 451 and `api.bybit.com` REST 403, but the venues'
WebSocket hosts are reachable.

- Bybit runs through `src/bybit_ws.py`, a cryptofeed `Bybit` subclass (like the Coinbase hack, guarded by the
  cryptofeed pin) that lists BTC/ETH/SOL perps statically instead of calling REST and subscribes to
  `orderbook.1000` (1000 levels per side; cryptofeed hard-codes 200). Verified live (undated): inverse sizes are
  USD contracts, `notional_usd == size*price` on every row, reach ~22 bps BTC-USDT / ~180 bps BTC-USD (SOL:
  linear USDT only).
- Binance runs through `src/binance_ws.py` (`BinanceFutures` subclass): static BTCUSDT/ETHUSDT/SOLUSDT list,
  `aggTrade` trades and the partial book stream `<symbol>@depth20@100ms` (cryptofeed's incremental book needs a
  REST snapshot, which is blocked). Only 20 levels, so reach is ~0.35 bps BTC / ~0.8 bps ETH and every depth
  bucket from 1 bp up is a lower bound (shown as such); trades are complete (base-coin sizes,
  `notional_usd == size*price` verified live).

## Liquidity metrics (`perps_liquidity`, view `perps_liquidity_1m`)

One row per instrument per ~1 s, TTL 3 days, computed at ingest from the *whole* in-memory book
(`liquidity.compute_liquidity`), because the stored `orderbooks` top-20 reach only 0.4-4.7 bps from mid
(`perps_feeds.liquidity_callback` -> `writer.write_liquidity`, routed through the writer channel).

- Timestamps: `timestamp` = the shared writer's stamp (it used to be the venue's book time: as-of joins against
  trades then looked ahead by the exchange -> receipt delay, 14 ms Coinbase to 219 ms Deribit / 401 ms
  Hyperliquid p50, and write amp p99 was 31,488); `receipt_timestamp` = receipt of the newest book update the row
  was computed from (Hyperliquid: raw or `nSigFigs` aggregated book, whichever is newer,
  `DeepBooks.extend_with_receipt`: books and receipt under one lock); `exchange_timestamp` = venue time. Deploy
  note: `timestamp` changed meaning at the deploy of the shared writer (venue time before, writer stamp after),
  so never compare `timestamp` across that boundary; use `exchange_timestamp` / `receipt_timestamp`. The columns
  are added by init and are NULL on older rows.
- Columns: mid, best_bid/ask, spread_bps, bid/ask_levels, `bid_reach_bps` / `ask_reach_bps` (coverage),
  `bid_usd_{1,2,3,5,10,25,50,100}bp` / `ask_usd_...` (USD resting within N bps of mid, cumulative),
  `buy/sell_slip_bps_{10k,50k,100k,250k,500k,1m,5m}` (market order walk vs mid; NULL = the published book cannot
  fill it).
- Venues publish different amounts: Deribit the whole book, OKX 400 levels per side (reach ~6 bps BTC-USDT, ~18
  BTC-USD, ~16 ETH-USDT, ~40 ETH-USD; already at its WebSocket maximum), Hyperliquid 20 levels (~2.4 bps BTC) at
  only ~10 updates/min. A bucket wider than a venue's reach is a lower bound: always compare against
  `*_reach_bps`.
- Hyperliquid's raw 20-level book is extended with its WebSocket `nSigFigs=4/3` aggregated books
  (`liquidity.DeepBooks`, depth out to ~230 bps BTC; bucket-edge approximation, so those buckets are lower
  bounds). `bid/ask_reach_bps` deliberately stays the exact raw-book reach (~2.4 bps BTC / ~7.8 bps ETH), and
  every wider bucket shows as a lower bound.
- The cryptofeed numpy values must be plain Python floats before they reach the SDK (it rejects `numpy.float64`).
- Dedup `(timestamp, exchange, symbol, receipt_timestamp)`.

## Top of book (`bbo`)

One table for every 1-level quote: Hyperliquid perps (perps process, `write_bbo`) and the spot Coinbase / Kraken
tickers (ingest `quotes` channel, `QuestDBWriter.write_quote` = `write_bbo`; the former `quotes` table and
`quotes_1s` view were dropped).

- Columns: timestamp, exchange, symbol, bid, bid_size, ask, ask_size, exchange_timestamp, receipt_timestamp;
  PARTITION BY HOUR, WAL, TTL 1 DAY (`QUESTDB_BBO_TTL`); DEDUP `(timestamp, exchange, symbol, receipt_timestamp)`.
- `Venue.bbo_interval` is 0.1 s: a trailing write keeps the latest update of each window.
- Subscribe with `symbols=` (the crossarb dashboard filters to its perp symbols, `crossarb_lib.bbo_symbols`).
- `orderbooks` holds only the full books (20 levels). Consumers wanting Hyperliquid's freshest top of book read
  both (the crossarb dashboard merges the two push subscriptions, newest `receipt_timestamp` per venue wins, so
  frame ties and spool replays cannot pick an older quote).

## Views over perps data

`perps_trades_10s` (closed 10 s buckets; the dashboard's windows UNION the newest three 10 s buckets from
`trades`) and `perps_liquidity_1m`; compute belongs in these QuestDB views, read by `qdb_feed.feed_query`
([notebooks.md](notebooks.md)). `spot_trades_10s` was dropped (the dashboard reads spot from raw `trades`).
