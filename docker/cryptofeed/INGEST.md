# Ingest: feeds, workers and the shared writer

```
feeds.yaml ─▶ supervisor ─┬─ worker 0..N (uvloop, one per shard of connections) ─┐
                          ├─ perps process (src/ingest/perps_process.py)        ─┼─ Unix socket ─▶ shared writer ─▶ QuestDB (QWP)
                          └─ shared writer (src/ingest/shared_writer.py)         ┘                  trades, bbo, orderbooks, perps_liquidity
```

- **`feeds.yaml`** lists venues, symbols and channels. Edit it and `docker compose restart cryptofeed`.
  - `trades` → table `trades` (replays dropped).
  - `bbo` → table `bbo`: top of book. `L1_BOOK` where cryptofeed has it, else `TICKER` with sizes read from the
    venue's payload (Coinbase, Kraken). Unchanged quotes are skipped; `conflate_ms` caps rows per symbol.
  - `books` → table `orderbooks`: top `depth` levels, at most one snapshot per symbol per `interval_ms`
    (the latest state is always written).
  - `processes: [perps]` starts the perps process ([perps.md](../../docs/perps.md)).
  - A key of an earlier format (`quotes:`, `legacy:`, `books_writer:`) is a startup error that names its replacement.
- **Sharding**: one websocket connection per venue / channel / `max_symbols_per_connection` symbols;
  connections are packed onto `workers` processes (default: CPUs − 1) by estimated message rate. Each worker has
  its own event loop (uvloop).
- **Supervisor** (`src/ingest/supervisor.py`, the container's entry point): creates tables and views, starts the
  workers, the `processes:` and the shared writer, and restarts any that exit (backoff 1 s → 60 s).
- **Shared writer** (`src/ingest/shared_writer.py`): the only process that sends `trades`, `orderbooks`, `bbo` and
  `perps_liquidity` to QuestDB. Why: each sender flush is one WAL commit per table, so N writers meant ~60
  commits/s on `orderbooks` at ~3 rows each, and QuestDB's CPU is mostly that per-commit overhead; rows stamped by
  several clocks also arrived out of order (write amplification in the thousands). One writer batches all
  producers into one commit per flush and stamps rows in commit order
  ([measurements](../../docs/performance.md#shared-writer-ab-on-a-throwaway-questdb-2026-12)). Stats rows
  (`ingest_stats`) stay on each producer's own sender.

## Timestamps

The same on `trades`, `orderbooks`, `bbo` and `perps_liquidity`:

| column | meaning | use it for |
|---|---|---|
| `timestamp` (designated) | the writer's stamp: `max(now_ns, previous + 1)`, one counter for the four tables `trades`, `orderbooks`, `bbo`, `perps_liquidity`, taken when the row is appended to the sender (commit order) | freshness ("newest row"), Deephaven TDS ordering, QuestDB's native `ASOF JOIN` (designated timestamps only): the "as recorded" view |
| `receipt_timestamp` | when cryptofeed (or the perps process) received the information, host wall clock; for a conflated row the receipt time of the NEWEST update in it; for `perps_liquidity` the receipt of the newest book update the metric was computed from (Hyperliquid: raw or aggregated `nSigFigs` book, whichever is newer); passed through the writer untouched | "what did we know when the trade arrived": `aj(trades, books, on=["exchange", "symbol", "receipt_timestamp"])` in Deephaven; in QuestDB re-key both sides (`SELECT * FROM (SELECT ... ORDER BY receipt_timestamp) TIMESTAMP(receipt_timestamp)`, the outer `SELECT *` is required) before `ASOF JOIN ... ON (exchange, symbol)`; latency analysis |
| `exchange_timestamp` | the venue's own clock (NULL if it gives none) | venue latency, cross-venue event time (clocks differ) |

The designated-timestamp `ASOF JOIN` is the as-recorded view: a book is stamped when the writer
appends it, up to one conflation interval (`books.interval_ms`, 50 ms) plus the socket hop after
its newest update was received, so it can be staler than what was known when the trade
arrived, and (producers are separate sockets) a book received just after a trade can carry an
earlier stamp. The receipt join has no look-ahead (book receipt <= trade receipt) but only sees
stored books: an update replaced inside a conflation window was never stored, so the book is
at most one interval old in terms of state. Every row has its own stamp, so `last()` /
`LATEST ON timestamp` / `last_by` never meet ties.

## The writer channel

- Channel (`src/ingest/writer_channel.py`; client `WriterClient`): a Unix stream socket (`WRITER_SOCKET`, default
  `/tmp/qdb-writer.sock`), one length-prefixed frame per row; the 2 x n float64 level arrays travel as
  raw bytes (no pickle). The producer extracts the levels and writes the frame with a
  non-blocking `send`, so it adds ~tens of microseconds, no thread hop and no extra flush wait.
- Trade ids: the writer owns the replay guard (every exchange seeded at its start, seen set of
  `QUESTDB_SEEN_TRADES`); the producers keep none, so a venue replay or a resend after a lost
  connection is dropped before it is stamped (a second stamp would be a new row to DEDUP
  `(timestamp, exchange, symbol, trade_id)`).
- The writer takes `flush_ms` and `stats_seconds` from `feeds.yaml` `defaults` like the workers
  (the supervisor passes them as `QUESTDB_AUTO_FLUSH_MS` / `STATS_SECONDS`).
- The writer reports as worker `<host>-writer` (name prefix `INGEST_NAME`), channels `trades`, `orderbooks`
  and `bbo` (rows/s, loop lag, rejections; `skipped` on trades = replays dropped). Producers still count
  `rows` for what they hand over.
- Graceful stop: the supervisor stops the producers first (they send, wait for the acks up to
  2 s and close their side), then gives the shared writer its own 10 s: it stops accepting, reads
  every connection to EOF (`WRITER_DRAIN_SECONDS`, default 8), flushes and exits (compose
  `stop_grace_period: 30s`). Perps reprobe restarts go through SIGTERM too, not `os._exit`.

## Delivery and hard kills

Exactly once for rows the writer acknowledged.

- The writer acknowledges (one u64 per connection: cumulative frames received on it, at most
  one small message per `flush_ms`) once the frames are durable against its own crash: after
  the flush that put them in its store-and-forward spool (`QUESTDB_SF_DIR`, compose default),
  or, without a spool, once QuestDB confirmed the flush's QWP frame (`acked_fsn`).
- The producer keeps a frame in its bounded backlog (`WRITER_BUFFER_MB`, default 64 per
  process) until it is acknowledged and, after a lost connection, sends every unacknowledged
  frame again in order (`resent`), flagged as a resend (high bit of the kind byte).
- Duplicates have two sources and both are closed. (1) The same QWP frame sent twice (the
  client's reconnect replay after a QuestDB restart; the spool replay after a writer
  restart, which also repeats frames that were committed but whose ack was not yet recorded
  on disk: measured ~6 rows per SIGKILL on a test table): same bytes, same stamps, so DEDUP
  collapses them. `trades` keys `(timestamp, exchange, symbol, trade_id)`; `orderbooks`, `bbo`,
  `perps_liquidity` `(timestamp, exchange, symbol, receipt_timestamp)` (receipt in the key
  so rows sharing a stamp are never merged). (2) A producer resend
  of a frame the writer, or its killed predecessor, already stored: it would get a new stamp,
  invisible to DEDUP. Trades: the trade-id guard. The other three: `ResendGuard` in
  `shared_writer.py`, `(kind, exchange, symbol, receipt ns)` of the last `QUESTDB_SEEN_BOOKS`
  (100,000) rows, checked only for flagged frames.
- Start-up order, before the writer accepts any producer (`shared_writer.prepare`): wait until
  QuestDB confirmed every frame the sender recovered from the spool (`published_fsn` vs
  `acked_fsn`), wait until the WAL of the four tables is applied and the sequencer txn held
  still for two polls (a killed predecessor's last frame may still be committing), then seed
  the trade-id guard and `ResendGuard` (rows within 120 s of each table's newest row). Takes
  ~0.25 s; bounded by `WRITER_START_WAIT_SECONDS` (60), past which it starts anyway with a
  warning (only a double fault, e.g. QuestDB down while the writer restarts, can then store
  a resend twice).
- Measured ([performance.md](../../docs/performance.md), 2026-12): 0 duplicates and 0 lost acknowledged rows over 10
  writer SIGKILLs, 3 QuestDB restarts, 3 QuestDB SIGKILLs, 5 container SIGKILLs; 7878a58
  stored 20 orderbooks and 10 bbo duplicates over 10 writer SIGKILLs.
- Loss: rows the writer acknowledged are never lost (spool or QuestDB has them). A producer
  killed hard (or the whole container) loses what it had not got acknowledged: the frames
  since the writer's last flush, about one `flush_ms` window plus the socket hop. Also lost: rows beyond the backlog bound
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
  `writer.rejections` / `ingest_stats` and logged. A schema mismatch is Terminal for the
  whole SDK connection (measured, QuestDB 10.2.0, `bbo.ask_size` retyped to BOOLEAN on the
  e2e stack): every later `row()` / `flush()` of every table raises
  `QuestDBServerRejectionError`, also after the schema is fixed, so all four tables stopped
  until the writer process was restarted. The writer therefore exits (code 3,
  `watch_terminal`) on the first Terminal diagnostic, acknowledging nothing; the supervisor
  starts a new one (backoff 1 s doubling to 60 s), which replays the spool and gets every
  producer's unacknowledged frames again. While the cause persists the replayed frame is
  rejected again and the writer restarts at the backoff (no rows stored, producers buffer
  up to their bound and count drops in `discarded`); once fixed, ingest resumes within one
  backoff. Measured: 40 s mismatch, then fixed: 0 missing Binance / Coinbase trade ids,
  0 duplicate keys, all four tables back. Without a spool the rejected frame's rows are
  lost (`acked_fsn` moves past it).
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

## Durability, health, filtered subscriptions

- **Durability**: the QuestDB client's store-and-forward spool (`QUESTDB_SF_DIR`, volume
  `cryptofeed-spool`) keeps unacknowledged rows across QuestDB outages and container restarts
  (10 GiB per sender by default; without a spool the client keeps 128 MiB in memory). The spool is the
  writer's; producers hold only unacknowledged frames.
- **Health**: every 10 s each worker writes msgs/s, rows/s, exchange→receipt delay p50/p99,
  event-loop lag p99/max, rejections and memory to `ingest_stats`. The view `ingest_health` has the
  newest row per worker/channel, and `notebooks/ingest_dashboard.py` is the live Deephaven dashboard.
- **Users subscribe to a few symbols**: `push_table("bbo", symbols=["BTC-USD", "ETH-USD"])`.
  QuestDB filters before sending (`SUBSCRIBE bbo WHERE symbol IN (...)`).

## Sizing

Measured on one core (synthetic messages; our code only, with cryptofeed's parsing and the QuestDB
client's encoding excluded): trades ~175k msg/s; quotes ~250k msg/s (75% unchanged, skipped);
books ~70k updates/s conflated to one row per symbol per 250 ms. Trade path 2.2 µs vs 3.8 µs before
(1.8×). In production cryptofeed's JSON parsing and book maintenance dominate, so size by the
dashboard: **loop lag p99 above ~50 ms means a worker is saturated.** Add workers, lower
`max_symbols_per_connection`, raise `conflate_ms`/`interval_ms`, or move heavy books to their own venue
entry.

QuestDB side: symbol columns get capacity 16384 (`QUESTDB_SYMBOL_CAPACITY`); existing tables are raised at
startup. Each writer flush is one WAL commit per table. Current config: `flush_ms: 50` and spot
`books.interval_ms: 50` in `feeds.yaml` (`QUESTDB_AUTO_FLUSH_MS=50` in compose; 25 ms measured worse under host
load). `flush_mode: adaptive` (default): a row after a quiet `flush_ms` is sent at once, later rows of a burst wait
for last flush + `flush_ms`, so commits/s do not rise.

## `QuestDBWriter` (`src/questdb_writer.py`)

The one class every process writes through (`write_trade`, `write_orderbook` with a 2D numpy array,
`write_bbo`, `write_liquidity`, `execute_sql` over REST). Facts worth knowing:

- **SDK**: `questdb` pinned 6.1.0 (needs QuestDB >= 10). QWP over WebSocket by default; `protocol="http"` / `QUESTDB_PROTOCOL=http` selects ILP/HTTP. The numpy values of
  cryptofeed must be plain Python floats before they reach the SDK (it rejects `numpy.float64`).
- **Rows** are appended per tick and published every `QUESTDB_AUTO_FLUSH_MS` (code default 50; compose and
  `feeds.yaml` also set 50). `row()` never blocks; rows are visible ~20-150 ms after the tick (ILP/HTTP
  defaults: ~560 ms median) and a multi-second server outage is buffered and replayed without loss. Do not
  call `flush(wait=True)` per tick (~10 ms each). Server rejections arrive asynchronously
  (`writer.rejections`, logged).
- **Flush mode** (`QUESTDB_FLUSH_MODE=adaptive|interval`, `flush_mode` in `feeds.yaml` defaults, default
  adaptive; the supervisor exports it to every child, so workers, the shared writer and the perps feed agree).
  Adaptive sets the SDK's `auto_flush_interval=off` and drives flushes itself from `_arm_flush` (leading +
  trailing edge throttle: a row arriving at least `flush_ms` after the last flush is published on the next loop
  iteration, otherwise a flush is armed for last flush + `flush_ms`; at most one flush per interval, so WAL
  commits/s stay as in interval mode; the SDK's 600-row trigger remains). `interval` restores the SDK interval
  plus a timer: the SDK evaluates its interval only when the next row is appended, so `_arm_flush` also flushes
  the last row of a quiet feed on the event loop.
- **Stamping**: the designated timestamp of `trades`, `orderbooks`, `bbo` and `perps_liquidity` is the writer's
  strictly increasing stamp (`_stamp`: `max(now_ns, previous + 1)`); the receipt time is the `receipt_timestamp`
  column. There is no server-stamp option.
- **Trade replay guard** (`seed_seen_trades`, `replays_skipped`): replayed trades are dropped client side (the id
  is remembered only after `sender.row()` succeeded). The shared writer seeds every exchange at start: the
  newest 20,000 ids per (exchange, symbol) within 6 h (`SEEN_PER_KEY`) up
  to the `QUESTDB_SEEN_TRADES` cap (500,000). Busy symbols therefore cover minutes to ~2 h, quiet ones the full
  6 h; the start-up log says where a bound truncated (`replay guard: ...`, `WARNING: replay guard seeded ...`).
  Why it exists: DEDUP keys on the designated timestamp, and a replay (Coinbase re-sends `last_match` on every
  subscribe; restarts) gets a fresh stamp.
- **trades DEDUP** `(timestamp, exchange, symbol, trade_id)`: `trade_id` must stay in the key (thousands of
  timestamps hold several distinct trades) and must never be NULL: NULL ids collapse distinct trades, so the
  writer substitutes a unique `rx-...` id. Rows stored before DEDUP was enabled are not rewritten. Stored
  timestamps are `TIMESTAMP_NS` but the sources only give microseconds; sub-microsecond digits are float noise.
- `QUESTDB_REST_TIMEOUT_S` (30): timeout of the REST SQL helper (`src/rest_sql.py`).

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `INGEST_ORDERBOOKS` | `1` (compose passes `${INGEST_ORDERBOOKS:-1}`) | `0` / `false` / `no` / `off` drops the `books` channel from the plan: no `orderbooks` rows from spot workers or the perps feed (perps liquidity metrics are still computed and written); `make health` follows it (`--orderbooks auto`). QuestDB CPU measured 2026-12: ~2.1 cores off vs 4.4-5.8 on ([performance.md](../../docs/performance.md)). Restart cryptofeed after changing it |
| `INGEST_NAME` | container hostname | Prefix of the worker names reported to `ingest_stats` / `ingest_health` (`<name>-w<i>`, `<name>-writer`); set it to tell several cryptofeed deployments apart |
| `INGEST_PLAN` | `/tmp/ingest-plan.json` | Where the supervisor writes the shard plan (JSON) that workers read |
| `INGEST_SKIP_INIT` | unset | `1` skips `init_tables()` at supervisor start (tests, or when another process owns the DDL) |
| `FEEDS_CONFIG` | `/cryptofeed/feeds.yaml` | The feeds file |
| `QUESTDB_SENDER_ID` | `writer` | Store-and-forward `sender_id` of a `QuestDBWriter` that was not given one (workers use `ingest-w<i>`, the shared writer `ingest-writer`); must be stable per process and unique per spool directory |
| `QUESTDB_SF_DIR` | compose: the spool volume | Store-and-forward spool (QWP only) |
| `QUESTDB_AUTO_FLUSH_MS`, `QUESTDB_FLUSH_MODE` | 50 (compose, `feeds.yaml`), adaptive | see above; the supervisor sets them from `feeds.yaml` |
| `QUESTDB_SEEN_TRADES`, `QUESTDB_SEEN_BOOKS` | 500,000; 100,000 | Trade replay guard cap; `ResendGuard` size |
| `WRITER_SOCKET`, `WRITER_BUFFER_MB`, `WRITER_DRAIN_SECONDS`, `WRITER_START_WAIT_SECONDS` | `/tmp/qdb-writer.sock` (set by the supervisor), 64, 8, 60 | the shared writer (see above) |
| `PERP_VENUES`, `PERP_REPROBE_SECONDS` | all five, 600 | perps process, see [perps.md](../../docs/perps.md) |
| `QUESTDB_HOST`, `QUESTDB_PORT`, `QUESTDB_PROTOCOL`, `QUESTDB_TOKEN` | `questdb`, 9000, ws, unset | connection (the token for tenant mode) |

## Licence and attribution

cryptofeed 3.0.1 is AGPL-3.0-or-later and requires every work derived from it to display: "This
product includes software developed by Bryant Moscon (https://github.com/bmoscon/cryptofeed)".
Several files here derive from it; see [NOTICE](NOTICE).
