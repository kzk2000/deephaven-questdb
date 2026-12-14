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
  supervisor starts one more process, `src/ingest/books_writer.py`, and every `trades`, `orderbooks`,
  `bbo` and `perps_liquidity` row of the workers and the perps feed goes to it instead of to the producer's own QWP sender.
  Why: each sender flushes every `flush_ms` and each flush is one WAL commit per table, so N
  writers meant ~60 commits/s on `orderbooks` at ~3 rows each, and QuestDB's CPU is mostly that
  per-commit overhead. One writer batches all producers into one commit per flush. Stats rows
  stay on the producer's sender.
  - **Which timestamp for what** (the same on `trades`, `orderbooks`, `bbo`, `perps_liquidity`):

    | column | meaning | use it for |
    |---|---|---|
    | `timestamp` (designated) | the writer's stamp: `max(now_ns, previous + 1)`, one counter for the three tables, taken when the row is appended to the sender (commit order) | freshness ("newest row"), Deephaven TDS ordering, QuestDB's native `ASOF JOIN` (designated timestamps only): the "as recorded" view |
    | `receipt_timestamp` | when cryptofeed (or the perps process) received the information, host wall clock; for a conflated row the receipt time of the NEWEST update in it; for `perps_liquidity` the receipt of the newest book update the metric was computed from (Hyperliquid: raw or aggregated `nSigFigs` book, whichever is newer); passed through the writer untouched | "what did we know when the trade arrived": `aj(trades, books, on=["exchange", "symbol", "receipt_timestamp"])` in Deephaven; in QuestDB re-key both sides (`SELECT * FROM (SELECT ... ORDER BY receipt_timestamp) TIMESTAMP(receipt_timestamp)`, the outer `SELECT *` is required on 10.2.0) before `ASOF JOIN ... ON (exchange, symbol)`; latency analysis |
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
    `(timestamp, exchange, symbol, trade_id)`).
  - Channel (`src/ingest/books_channel.py`): a Unix stream socket (`BOOKS_SOCKET`, default
    `/tmp/qdb-books.sock`), one length-prefixed frame per row; the 2 x n float64 level arrays travel as
    raw bytes (no pickle). The producer extracts the levels (as before) and writes the frame with a
    non-blocking `send`, so it adds ~tens of microseconds, no thread hop and no extra flush wait.
  - Delivery and hard kills (exactly once for rows the writer acknowledged):
    - The writer acknowledges (one u64 per connection: cumulative frames received on it, at most
      one small message per `flush_ms`) once the frames are durable against its own crash: after
      the flush that put them in its store-and-forward spool (`QUESTDB_SF_DIR`, compose default),
      or, without a spool, once QuestDB confirmed the flush's QWP frame (`acked_fsn`).
    - The producer keeps a frame in its bounded backlog (`BOOKS_BUFFER_MB`, default 64 per
      process) until it is acknowledged and, after a lost connection, sends every unacknowledged
      frame again in order (`resent`), flagged as a resend (high bit of the kind byte).
    - Duplicates have two sources and both are closed. (1) The same QWP frame sent twice (the
      client's reconnect replay after a QuestDB restart; the spool replay after a writer
      restart, which also repeats frames that were committed but whose ack was not yet recorded
      on disk: measured ~6 rows per SIGKILL on a test table): same bytes, same stamps, so DEDUP
      collapses them. `trades` keys `(timestamp, exchange, symbol, trade_id)`; `orderbooks`, `bbo`,
      `perps_liquidity` now `(timestamp, exchange, symbol, receipt_timestamp)` (receipt in the key
      so rows sharing a stamp under opt-in server stamps are never merged). (2) A producer resend
      of a frame the writer, or its killed predecessor, already stored: it would get a new stamp,
      invisible to DEDUP. Trades: the trade-id guard. The other three: `ResendGuard` in
      `books_writer.py`, `(kind, exchange, symbol, receipt ns)` of the last `QUESTDB_SEEN_BOOKS`
      (100,000) rows, checked only for flagged frames.
    - Start-up order, before the writer accepts any producer (`books_writer.prepare`): wait until
      QuestDB confirmed every frame the sender recovered from the spool (`published_fsn` vs
      `acked_fsn`), wait until the WAL of the four tables is applied and the sequencer txn held
      still for two polls (a killed predecessor's last frame may still be committing), then seed
      the trade-id guard and `ResendGuard` (rows within 120 s of each table's newest row). Takes
      ~0.25 s; bounded by `BOOKS_START_WAIT_SECONDS` (60), past which it starts anyway with a
      warning (only a double fault, e.g. QuestDB down while the writer restarts, can then store
      a resend twice).
    - Measured (CLAUDE.md, "Books writer"): 0 duplicates and 0 lost acknowledged rows over 10
      writer SIGKILLs, 3 QuestDB restarts, 3 QuestDB SIGKILLs, 5 container SIGKILLs; 7878a58
      stored 20 orderbooks and 10 bbo duplicates over 10 writer SIGKILLs.
    - Loss: rows the writer acknowledged are never lost (spool or QuestDB has them). A producer
      killed hard (or the whole container) loses what it had not got acknowledged: the frames
      since the writer's last flush, about one `flush_ms` window plus the socket hop. That is
      the same as the per-process design before the shared writer (a process's unflushed SDK
      buffer, up to one flush window, died with it). Also lost: rows beyond the backlog bound
      (oldest dropped, `ingest_stats.discarded`, logged; frames the writer already has but did
      not ack yet are released first and counted too, so the number can over-count) and rows
      unacknowledged when a producer's shutdown deadline passes (counted).
    - Trades without a venue id get a unique `rx-<receipt ns>-<pid>-<n>` id from the producer
      (`encode_trade`), so the frame and any resend of it carry the same id and the trade-id
      guard recognises the resend (none of the configured venues sends trades without ids).
    - A failed flush acknowledges nothing (only `after_flush` of a successful flush does), so
      rows still in the SDK buffer are never acknowledged. If the SDK discards its buffer
      (`BatchTooLarge` "... rows were discarded", e.g. the frame cap shrank on reconnect), the
      writer forgets the guard keys of every row appended since the last good flush and closes
      the connections that sent them without an ack: their producers resend and the rows are
      written again. A row too large for a frame on its own is skipped (counted).
    - The stamp clock starts above the newest designated timestamp of the four tables
      (`QuestDBWriter.seed_stamp` in `prepare`), so a host clock behind the previous writer's
      newest stamp cannot put new rows below `max(timestamp)`.
    - Server rejections: QuestDB answers per QWP frame (the SDK's `SenderError` carries
      `from_fsn`..`to_fsn`), and one frame is one writer flush, i.e. rows of EVERY producer and
      of all four tables. A retriable rejection is replayed by the SDK (nothing lost). A
      terminal / drop-and-continue rejection completes the frame (`acked_fsn` moves past it)
      and its rows are not stored, including other producers' rows the writer has already
      acknowledged (spool mode acks at the flush; no-spool mode at `acked_fsn`, which also
      advances on such a rejection). Rows are type-checked by the SDK in `row()` (those errors
      are skipped per row), so a server rejection means a schema / permission / table state
      problem that hits every frame of that table, not one bad producer row; it is counted in
      `writer.rejections` / `ingest_stats` and logged. Not verified against a real QuestDB:
      whether QuestDB applies the other tables of a rejected frame (needs a disposable test).
    - Measured send path unchanged (`send_book` p50 ~11 us; frame -> writer 1.1 ms).
  - Graceful stop: the supervisor stops the producers first (they send, wait for the acks up to
    2 s and close their side), then gives the books writer its own 10 s: it stops accepting, reads
    every connection to EOF (`BOOKS_DRAIN_SECONDS`, default 8), flushes and exits (compose
    `stop_grace_period: 30s`). Perps reprobe restarts go through SIGTERM too, not `os._exit`.
  - Deploy note: with this writer the designated `timestamp` of `perps_liquidity` changes meaning
    at deploy, from the venue's book time to the writer stamp (venue time is now
    `exchange_timestamp`, receipt `receipt_timestamp`); rows before and after the deploy differ.
  - The writer takes `flush_ms` and `stats_seconds` from `feeds.yaml` `defaults` like the workers
    (the supervisor passes them as `QUESTDB_AUTO_FLUSH_MS` / `STATS_SECONDS`).
  - A frame whose body does not decode is skipped (counted, acknowledged); a broken length closes
    the connection after the earlier frames were applied, flushed and acknowledged. A row the
    sender rejects with ValueError/TypeError/KeyError is skipped and acknowledged; any other write
    exception is NOT acknowledged: the connection closes after the earlier frames are flushed and
    acked, the producer resends from that frame, and a frame failing 3 times is skipped (poison),
    counted only when the sender wrote some other row since the previous failure (a sender that
    fails on every row, e.g. a full or closed spool, never makes a frame poison; the failure
    table is a bounded LRU of 1,024 frames). Without a spool, pending acks are coalesced per
    QWP frame (at most 256 entries) and polled every 2 ms, backing off to 100 ms while QuestDB
    confirms nothing.
  - The writer reports as worker `<host>-books`, channels `trades`, `orderbooks` and `bbo` (rows/s,
    loop lag, rejections; `skipped` on trades = replays dropped). Producers still count `rows` for
    what they hand over. `QUESTDB_SERVER_TS=1` (opt-in server stamps for orderbooks/bbo) is read by
    the writer; trades never use it.
  - `per_worker` is the fallback (each process writes its own trades, books and bbo and keeps its own
    replay guard); each process stamps its trades from its own clock, so trade timestamps are
    ordered only per process and commits from several processes are out of order again. For
    `orderbooks` / `bbo` the supervisor therefore exports `QUESTDB_SERVER_TS=1` in this mode
    (server stamps: commit order, what readers such as the TDS settle assume) unless
    `QUESTDB_SERVER_TS` is set explicitly; switching is a restart.
  - Measured on the live stack (10 min each, 173 orderbooks rows/s, 57 bbo rows/s, same rows per
    exchange in both modes): orderbooks commits/s 62.4 -> 18.4 (2.8 -> 9.3 rows/commit), QuestDB CPU
    4.64 -> 3.50 cores, receipt -> pushed p50/p90/p99 44/60/92 -> 34/55/80 ms (a 5-min repeat of
    per_worker under host load 22: 4.22 cores, 47/67/106 ms), worker loop lag p99 unchanged (max
    3-8 ms, books writer 8 ms). Hard kill of the writer: restarted by the supervisor in ~1 s, no
    receipt gap above the usual 0.4 s on any exchange/symbol (measured before acks were added).
- **Durability**: the QuestDB client's store-and-forward spool (`QUESTDB_SF_DIR`, volume
  `cryptofeed-spool`) keeps unacknowledged rows across QuestDB outages and container restarts
  (10 GiB per sender by default; without a spool the client keeps 128 MiB in memory). With the
  shared writer the spool is the writer's; producers hold only unacknowledged frames.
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

QuestDB side: `bbo` is HOUR-partitioned with a 1-day TTL (`QUESTDB_BBO_TTL`), DEDUP `(timestamp, exchange, symbol, receipt_timestamp)` (like `orderbooks` and `perps_liquidity`), designated
timestamp stamped by the writer (the earlier `quotes` table and `quotes_1s` view are gone).
Symbol columns get capacity 16384 (`QUESTDB_SYMBOL_CAPACITY`); existing tables are raised at startup. Each worker flush is one WAL commit per table: keep `flush_ms` ≥ 50 with many workers.
Current config: `flush_ms: 50` and spot `books.interval_ms: 50` in `feeds.yaml` (`QUESTDB_AUTO_FLUSH_MS=50` in compose; 25 ms measured worse under host load). `flush_mode: adaptive` (default; env `QUESTDB_FLUSH_MODE`; `interval` = fixed timer): a row after a quiet `flush_ms` is sent at once, later rows of a burst wait for last flush + `flush_ms`, so commits/s do not rise.

## Tested (2026-10-17, synthetic feeds into a real QuestDB; historical)

3 workers, 320 symbols, ~2.6k msg/s, 20 s: trades 32,320 sent = 32,320 stored (replays dropped, no
duplicate ids), quote changes 8,320 = 8,320, books 618 = 618, stats and health rows present (quotes then went
to a `quotes` table and a `quotes_1s` view, since removed: they go to `bbo` now). Workers survived a QuestDB restart. A Deephaven subscription filtered to
3 of 320 symbols stayed equal to QuestDB (210 = 210) across that restart. Unit tests:
`tests/unit/test_ingest.py`. Not run in that session (historical): cryptofeed against live venues; the live stack has run it against Coinbase, Kraken, Bitstamp and the perps venues since.
