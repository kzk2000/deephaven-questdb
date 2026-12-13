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
  - `quotes` → `bbo`: top of book (the channel keeps its name; rows go to the `bbo` table with the writer's
    stamp and `receipt_timestamp`, like Hyperliquid's perps BBO). `L1_BOOK` where cryptofeed has it (Deribit, Hyperliquid, ...),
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
  supervisor starts one more process, `src/ingest/books_writer.py`, and every `trades`, `orderbooks` and
  `bbo` row of the workers and the perps feed goes to it instead of to the producer's own QWP sender.
  Why: each sender flushes every `flush_ms` and each flush is one WAL commit per table, so N
  writers meant ~60 commits/s on `orderbooks` at ~3 rows each, and QuestDB's CPU is mostly that
  per-commit overhead. One writer batches all producers into one commit per flush. Stats and
  liquidity rows stay on the producer's sender.
  - **Which timestamp for what** (the same on `trades`, `orderbooks`, `bbo`):

    | column | meaning | use it for |
    |---|---|---|
    | `timestamp` (designated) | the writer's stamp: `max(now_ns, previous + 1)`, one counter for the three tables, taken when the row is appended to the sender (commit order) | freshness ("newest row"), Deephaven TDS ordering, QuestDB's native `ASOF JOIN` (designated timestamps only): the "as recorded" view |
    | `receipt_timestamp` | when cryptofeed (or the perps process) received the information, host wall clock; for a conflated row the receipt time of the NEWEST update in it; passed through the writer untouched | "what did we know when the trade arrived": `aj(trades, books, on=["exchange", "symbol", "receipt_timestamp"])` in Deephaven; in QuestDB re-key both sides (`SELECT * FROM (SELECT ... ORDER BY receipt_timestamp) TIMESTAMP(receipt_timestamp)`, the outer `SELECT *` is required on 10.2.0) before `ASOF JOIN ... ON (exchange, symbol)`; latency analysis |
    | `exchange_timestamp` | the venue's own clock (NULL if it gives none) | venue latency, cross-venue event time (clocks differ) |

    The designated-timestamp `ASOF JOIN` is the as-recorded view: a book is stamped when the writer
    appends it, up to one conflation interval (`books.interval_ms`, 50 ms) plus the socket hop after
    its newest update was received, so it can be staler than what was known when the trade
    arrived, and (producers are separate sockets) a book received just after a trade can carry an
    earlier stamp. The receipt join has no look-ahead (book receipt <= trade receipt) but only sees
    stored books: an update replaced inside a conflation window was never stored, so the book is
    at most one interval old in terms of state. Rows no longer share a timestamp within a frame
    (one stamp per row), so `last()` / `LATEST ON timestamp` / `last_by` no longer meet ties.
  - Trade ids: the writer owns the replay guard (every exchange seeded at its start, seen set of
    `QUESTDB_SEEN_TRADES`); the producers keep none, so a venue replay or a resend after a lost
    connection is dropped before it is stamped (a second stamp would be a new row to DEDUP
    `(timestamp, exchange, symbol, trade_id)`). A QWP reconnect replays the same frame bytes
    (same stamps), which DEDUP still catches. Residual: a frame the writer had in its sender but
    not yet delivered when it was hard-killed is replayed from the spool AND resent by the
    producer; the resend is not in the seed (not yet in QuestDB) and is stored twice with two
    stamps (at most ~one flush window of trades, only on a hard kill).
  - Channel (`src/ingest/books_channel.py`): a Unix stream socket (`BOOKS_SOCKET`, default
    `/tmp/qdb-books.sock`), one length-prefixed frame per row; the 2 x n float64 level arrays travel as
    raw bytes (no pickle). The producer extracts the levels (as before) and writes the frame with a
    non-blocking `send`, so it adds ~tens of microseconds, no thread hop and no extra flush wait.
  - Delivery (at-least-once): the writer sends one u64 acknowledgement per connection after each
    flush of its QuestDB sender (cumulative frames received on that connection, so the rows are in
    the sender and its `QUESTDB_SF_DIR` spool), at most one small message per `flush_ms`, never per
    row. The producer keeps a frame in its bounded backlog (`BOOKS_BUFFER_MB`, default 64 per
    process) until it is acknowledged, not until the kernel took it, and after a lost connection
    (writer crash, restart) sends every unacknowledged frame again in order (`resent`). A hard kill
    therefore loses nothing; the price is duplicates: a crash between the writer's flush and its ack
    repeats the frames of about one flush window (orderbooks and bbo have no DEDUP; rows keep their
    `receipt_timestamp`, the stamp is the replay time; repeated trades are dropped by the id guard). Measured send path unchanged
    (`send_book` p50 10.8 us before, 11.3 us now; frame -> writer 1.1 ms; acks arrive within one
    flush window after the last row). Rows are lost only beyond the backlog bound (oldest dropped,
    `ingest_stats.discarded`, logged; frames the writer already has but did not ack yet are
    released first and are counted too, so the number can over-count) or when a producer's
    shutdown deadline passes with frames unacknowledged (also counted).
  - Graceful stop: the supervisor stops the producers first (they send, wait for the acks up to
    2 s and close their side), then gives the books writer its own 10 s: it stops accepting, reads
    every connection to EOF (`BOOKS_DRAIN_SECONDS`, default 8), flushes and exits (compose
    `stop_grace_period: 30s`). Perps reprobe restarts go through SIGTERM too, not `os._exit`.
  - The writer takes `flush_ms` and `stats_seconds` from `feeds.yaml` `defaults` like the workers
    (the supervisor passes them as `QUESTDB_AUTO_FLUSH_MS` / `STATS_SECONDS`).
  - A frame whose body does not decode is skipped (counted, acknowledged); a broken length closes
    the connection after the earlier frames were applied, flushed and acknowledged. A row the
    sender rejects with ValueError/TypeError/KeyError is skipped and acknowledged; any other write
    exception is NOT acknowledged: the connection closes after the earlier frames are flushed and
    acked, the producer resends from that frame, and a frame failing 3 times is skipped (poison).
  - The writer reports as worker `<host>-books`, channels `trades`, `orderbooks` and `bbo` (rows/s,
    loop lag, rejections; `skipped` on trades = replays dropped). Producers still count `rows` for
    what they hand over. `QUESTDB_SERVER_TS=1` (opt-in server stamps for orderbooks/bbo) is read by
    the writer; trades never use it.
  - `per_worker` is the fallback (each process writes its own trades, books and bbo and keeps its own
    replay guard); each process stamps its own rows from its own clock, so timestamps are ordered
    only per process and commits from several processes are out of order again; switching is a restart.
  - Measured on the live stack (10 min each, 173 orderbooks rows/s, 57 bbo rows/s, same rows per
    exchange in both modes): orderbooks commits/s 62.4 -> 18.4 (2.8 -> 9.3 rows/commit), QuestDB CPU
    4.64 -> 3.50 cores, receipt -> pushed p50/p90/p99 44/60/92 -> 34/55/80 ms (a 5-min repeat of
    per_worker under host load 22: 4.22 cores, 47/67/106 ms), worker loop lag p99 unchanged (max
    3-8 ms, books writer 8 ms). Hard kill of the writer: restarted by the supervisor in ~1 s, no
    receipt gap above the usual 0.4 s on any exchange/symbol (measured before acks were added).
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
timestamp stamped by the writer (the earlier `quotes` table and `quotes_1s` view are gone).
Symbol columns get capacity 16384 (`QUESTDB_SYMBOL_CAPACITY`); existing tables are raised at startup. Each worker flush is one WAL commit per table: keep `flush_ms` ≥ 50 with many workers.
Current config: `flush_ms: 50` and spot `books.interval_ms: 50` in `feeds.yaml` (`QUESTDB_AUTO_FLUSH_MS=50` in compose; 25 ms measured worse under host load). `flush_mode: adaptive` (default; env `QUESTDB_FLUSH_MODE`; `interval` = fixed timer): a row after a quiet `flush_ms` is sent at once, later rows of a burst wait for last flush + `flush_ms`, so commits/s do not rise.

## Tested (2026-10-17, synthetic feeds into a real QuestDB; historical)

3 workers, 320 symbols, ~2.6k msg/s, 20 s: trades 32,320 sent = 32,320 stored (replays dropped, no
duplicate ids), quote changes 8,320 = 8,320, books 618 = 618, stats and health rows present (quotes then went
to a `quotes` table and a `quotes_1s` view, since removed: they go to `bbo` now). Workers survived a QuestDB restart. A Deephaven subscription filtered to
3 of 320 symbols stayed equal to QuestDB (210 = 210) across that restart. Unit tests:
`tests/unit/test_ingest.py`. Not run in that session (historical): cryptofeed against live venues; the live stack has run it against Coinbase, Kraken, Bitstamp and the perps venues since.
