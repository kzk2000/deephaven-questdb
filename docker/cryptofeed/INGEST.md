# Ingest at scale: many symbols, trades + top of book + books

```
feeds.yaml ─▶ supervisor ─┬─ worker 0 (uvloop) ── connections: binance/quotes x100, binance/trades x100 ─┐
                          ├─ worker 1           ── binance/quotes x100, binance/books x6, ...              ├─▶ QuestDB (QWP)
                          ├─ worker N ...                                                                  │   trades, bbo,
                          └─ legacy: perps (src/script/cryptofeed_3_perps.py)                             ─┘   orderbooks, ingest_stats
```

- **`feeds.yaml`** lists venues, symbols and channels. Edit it and `docker compose restart cryptofeed`.
  Channels:
  - `trades` → `trades` (fast path: no per-message dict; replays dropped).
  - `quotes` → `bbo`: top of book (the channel keeps its name; rows go to the `bbo` table with a server
    timestamp and `receipt_timestamp`, like Hyperliquid's perps BBO). `L1_BOOK` where cryptofeed has it (Deribit, Hyperliquid, ...),
    else `TICKER` with sizes read from the venue's payload (Binance, Coinbase, Kraken, OKX, Bybit).
    Unchanged quotes are skipped; `conflate_ms` caps rows per symbol.
  - `books` → `orderbooks`: top `depth` levels, at most one snapshot per symbol per `interval_ms`
    (the latest state is always written).
- **Sharding**: one websocket connection per venue/channel/`max_symbols_per_connection` symbols;
  connections packed onto `workers` processes (default: CPUs − 1) by estimated message rate.
  Each worker: its own event loop (uvloop) and QuestDB sender.
- **Supervisor** (`src/ingest/supervisor.py`, the container's entry point): creates tables and views,
  starts the workers and legacy feeds, restarts any that exit (backoff 1 s → 60 s).
- **Books writer** (`books_writer: shared | per_worker` in `feeds.yaml` defaults, or env `BOOKS_WRITER`
  to override it, e.g. `BOOKS_WRITER=shared docker compose up -d cryptofeed`): with `shared` the
  supervisor starts one more process, `src/ingest/books_writer.py`, and every `orderbooks` and `bbo` row
  of the workers and the perps feed goes to it instead of to the producer's own QWP sender.
  Why: each sender flushes every `flush_ms` and each flush is one WAL commit per table, so N
  writers meant ~60 commits/s on `orderbooks` at ~3 rows each, and QuestDB's CPU is mostly that
  per-commit overhead. One writer batches all producers into one commit per flush. Trades, stats and
  liquidity rows stay on the producer's sender (trades are DEDUPed on client stamps).
  - Channel (`src/ingest/books_channel.py`): a Unix stream socket (`BOOKS_SOCKET`, default
    `/tmp/qdb-books.sock`), one length-prefixed frame per row; the 2 x n float64 level arrays travel as
    raw bytes (no pickle). The producer extracts the levels (as before) and writes the frame with a
    non-blocking `send`, so it adds ~tens of microseconds, no thread hop and no extra flush wait.
  - If the writer is down (restart), the producer keeps the frames in a bounded in-memory backlog
    (`BOOKS_BUFFER_MB`, default 64 per process), reconnects every 0.2-0.5 s and replays them in
    order (rows keep their `receipt_timestamp`; the server timestamp is the replay time, as with
    the spool). Over the bound the oldest are dropped, counted (`ingest_stats.discarded`) and logged.
    Rows the dead writer had received but not yet flushed (up to `flush_ms`, plus the kernel socket
    buffer) are lost on a hard kill; the writer's own SF spool covers QuestDB outages as before.
  - The writer reports as worker `<host>-books`, channels `orderbooks` and `bbo` (rows/s, loop
    lag, rejections). Producers still count `rows` for what they hand over. `QUESTDB_SERVER_TS`
    is read by the writer: unchanged semantics.
  - `per_worker` is the previous behaviour (each process writes its own books); switching is a restart.
  - Measured on the live stack (10 min each, 173 orderbooks rows/s, 57 bbo rows/s, same rows per
    exchange in both modes): orderbooks commits/s 62.4 -> 18.4 (2.8 -> 9.3 rows/commit), QuestDB CPU
    4.64 -> 3.50 cores, receipt -> pushed p50/p90/p99 44/60/92 -> 34/55/80 ms (a 5-min repeat of
    per_worker under host load 22: 4.22 cores, 47/67/106 ms), worker loop lag p99 unchanged (max
    3-8 ms, books writer 8 ms). Hard kill of the writer: restarted by the supervisor in ~1 s, no
    receipt gap above the usual 0.4 s on any exchange/symbol.
- **Durability**: the QuestDB client's store-and-forward spool (`QUESTDB_SF_DIR`, volume
  `cryptofeed-spool`) keeps unacknowledged rows across QuestDB outages and container restarts.
- **Health**: every 10 s each worker writes msgs/s, rows/s, exchange→receipt delay p50/p99,
  event-loop lag p99/max, rejections and memory to `ingest_stats`. The view `ingest_health` has the
  newest row per worker/channel, and `notebooks/ingest_dashboard.py` is the live Deephaven dashboard.
- **Users subscribe to a few symbols**: `push_table("bbo", symbols=["BTC-USDT", "ETH-USDT"])`.
  QuestDB filters before sending (`SUBSCRIBE bbo WHERE symbol IN (...)`).

## Sizing

Measured on one core (synthetic messages; our code only, with cryptofeed's parsing and the QuestDB
client's encoding excluded): trades ~175k msg/s; quotes ~250k msg/s (75% unchanged, skipped);
books ~70k updates/s conflated to one row per symbol per 250 ms. Trade path 2.2 µs vs 3.8 µs before
(1.8×). In production cryptofeed's JSON parsing and book maintenance dominate, so size by the
dashboard: **loop lag p99 above ~50 ms means a worker is saturated.** Add workers, lower
`max_symbols_per_connection`, raise `conflate_ms`/`interval_ms`, or move heavy books to their own venue
entry. Beyond tens of thousands of messages/s per venue, a compiled ingester (Rust/Java) writing the
same tables is the next step.

QuestDB side: `bbo` is HOUR-partitioned with a 1-day TTL (`QUESTDB_BBO_TTL`), no DEDUP, designated
timestamp assigned by QuestDB (the earlier `quotes` table and `quotes_1s` view are gone).
Symbol columns get capacity 16384 (`QUESTDB_SYMBOL_CAPACITY`); existing tables are raised at startup. Each worker flush is one WAL commit per table: keep `flush_ms` ≥ 50 with many workers.
Current config: `flush_ms: 50` and spot `books.interval_ms: 50` in `feeds.yaml` (`QUESTDB_AUTO_FLUSH_MS=50` in compose; 25 ms measured worse under host load).

## Tested (2026-10-17, synthetic feeds into a real QuestDB; historical)

3 workers, 320 symbols, ~2.6k msg/s, 20 s: trades 32,320 sent = 32,320 stored (replays dropped, no
duplicate ids), quote changes 8,320 = 8,320, books 618 = 618, stats and health rows present (quotes then went
to a `quotes` table and a `quotes_1s` view, since removed: they go to `bbo` now). Workers survived a QuestDB restart. A Deephaven subscription filtered to
3 of 320 symbols stayed equal to QuestDB (210 = 210) across that restart. Unit tests:
`tests/unit/test_ingest.py`. Not run in that session (historical): cryptofeed against live venues; the live stack has run it against Coinbase, Kraken, Bitstamp and the perps venues since.
