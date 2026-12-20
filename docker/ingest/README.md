# Ingest

A standalone Rust service (crate `ingest`, one container, one process) that reads trades, top of book and order
books from the exchange WebSockets and writes them to QuestDB over QWP (WebSocket, `:9000`). It creates and
maintains the tables and views, stamps every row, and keeps rows that QuestDB has not yet acknowledged in a spool on
disk. What is ingested is `config/feeds.yaml`; how each exchange works is `config/exchanges/<name>.yaml` (see
[README "Configuration"](../../README.md#configuration-tickers-and-exchanges)).

Each configured exchange needs an adapter in `src/venues/`. A configured exchange without one makes `ingest run` log
`exchange X: no adapter in this build (known: ...)` and exit with code 2 before any connection; a wrong adapter
setting in the exchange file is a start error too.

## Data flow

```text
exchange WebSockets
  -> one task per connection (transport): receipt time taken right after the frame is read, before parsing
  -> venue adapter (parses one venue's frames into events)
  -> book + derive (order books, top of book, liquidity metrics, size conversion: rows in base coin)
  -> bounded queue
  -> the writer (ONE thread, ONE QWP sender): stamp, replay guard, batch
  -> spool (/var/spool/qdb) -> QuestDB WAL tables :9000
  (side channel) ingest_stats rows over plain HTTP, so health stays visible when the QWP writer is stuck
```

Every row of the four market-data tables passes the one writer: each flush is one WAL commit per table, so one
writer means few, large commits, and one stamp counter means rows reach the tables in commit order.

## Modules (`docker/ingest/src`)

| Module | What it does |
|---|---|
| `config` | reads `/config/feeds.yaml` and `/config/exchanges/*.yaml`, validates everything and reports all problems at once, builds the typed plan. `ingest check-config` prints it |
| `instrument`, `rows` | the instrument (stored name, venue name, contract type, size unit and size) and one row type per market-data table; sizes are in base coin |
| `decimal`, `events`, `book`, `derive` | exact decimals, normalised venue events, the order book with each venue's integrity rule (sequence, checksum, crossed book), and the rows derived from it: `orderbooks` (top levels, conflated, the last state is never lost), `bbo`, `perps_liquidity`, size conversion. No clock inside: every call gets the time |
| `venues/<name>` | one adapter per exchange: its frames to events, its subscribe messages, its integrity rule (eight adapters: `coinbase`, `kraken`, `bitstamp`, `okx`, `deribit`, `hyperliquid`, `binance_futures`, `bybit`) |
| `transport` | connections: connect timeout, backoff 1 s to 30 s with jitter (reset only by live data), restart of a connection whose code panicked, watchdog from `silence_timeout_s` (no live data) and 40 s (nothing received at all), subscribe pacing from the exchange file, `TCP_NODELAY`. A failing venue or refused symbol never stops another one |
| `writer` | the only QWP sender: stamp, replay guard, batching, flush policy, spool, recovery after rejection or a dead connection, start sequence, bounded stop |
| `schema` | creates what is missing, alters only what differs |
| `stats`, `sql`, `time` | `ingest_stats` rows, the HTTP SQL client, the clock |
| `app`, `main` | wiring, `run`, `check-config`, `healthcheck`, signals, the health thread |

Nothing outside `venues/` and the exchange files names an exchange (`tests/no_exchange_names.rs` scans all of `src/` except `venues/` for the exchange names of `config/exchanges/*.yaml`).

## Commands

| Command | What it does |
|---|---|
| `ingest run` (the container default) | start: schema, writer, feeds; stop on SIGTERM |
| `ingest check-config [dir]` | offline validation of the config folder and the resulting plan (connections, channels, symbols, venue names). `--online` also subscribes briefly and says per channel and symbol whether data or a refusal came back; a subscription that is accepted but delivers nothing shows as "subscribed, no data yet". Exit code 1 on any error. `make check-config [ARGS=--online]` runs it in the built image |
| `ingest healthcheck` | the image's Docker healthcheck (every 30 s, 120 s start period): reads `INGEST_HEALTH_FILE`, which a health thread rewrites every 5 s from the writer's own counters (never behind the stats thread's lock), and exits 0 when it is fresh (30 s) and says `ok`: the service loop is alive and the writer is not stuck. While the service waits for QuestDB at start (schema, writer) the file says `ok <time> starting`, so a slow QuestDB start is not unhealthy; after 10 minutes without a writer it says `bad`. A QuestDB outage alone does not make the container unhealthy for good |

`check-config` prints, per exchange, its endpoints, silence time and symbols with their venue names and channels; the
source is `src/config/report.rs`.

## Start and stop

Start (`Writer::start`), in this order; rows are accepted only after the last step:

1. wait for QuestDB, create or update tables and views (`schema`: only an ALTER that is needed, because every ALTER
   ends the push subscriptions on that table; a missing core table is created; a `timestamp` that is not
   `TIMESTAMP_NS` is an error that stops the start with exit code 3, with the table named: fix or drop it; any other failure, a table not yet visible included, is retried);
2. connect the sender; wait until QuestDB has confirmed every frame found in the spool (a killed predecessor's last
   frames), then until the WAL of the four tables is applied and has held still for a few polls;
3. seed the stamp above the newest `timestamp` of the four tables, so a host clock behind the last stored stamp cannot
   put rows below `max(timestamp)`;
4. seed the replay guard from the trades of the last 6 hours (at most 20,000 ids per instrument).

Each wait is bounded (60 s); past the bound the service starts with a warning, and a resent trade may then be stored
twice (a double fault: QuestDB down while the service restarts).

While it runs, the service also refreshes the materialized views (`schema/refresh.rs`: `orderbooks_1s` and
`perps_trades_10s` once per closed period, `perps_liquidity_1m` every 5 s); they stand still while it is stopped.

A crash (panic) in the code of one connection restarts that connection only; on any other thread it ends the process,
and the container's restart policy starts it again.

Stop: SIGTERM; the feeds stop (at most 8 s), the writer publishes what is queued and waits for QuestDB's last
acknowledgements (5 s). The whole stop is bounded at 27 s, inside the container's `stop_grace_period: 30s`: the writer
gets what is left of the 27 s (at most 20 s); the stats, view and health threads are not waited for, since one may sit in
an HTTP request to a QuestDB that does not answer. Rows already published stay in the spool. A SIGTERM during the start
takes the same way once the writer exists; before that nothing was taken yet and the process ends at once.

## Timestamps

The same on `trades`, `orderbooks`, `bbo` and `perps_liquidity`:

| Column | Meaning | Use it for |
|---|---|---|
| `timestamp` (designated) | the writer's stamp `max(now_ns, previous + 1)`: one counter for the four tables, taken when the row is appended to the sender, so it is strictly increasing in commit order | freshness ("newest row"), ordering, Deephaven TDS (settle 0), QuestDB's native `ASOF JOIN` (the "as recorded" view) |
| `receipt_timestamp` | host wall-clock time at which the service received the information, taken right after the frame was read. A conflated row carries the receipt of the NEWEST update in it; `perps_liquidity` the receipt of the newest book update the metric was computed from; the writer passes it through untouched | "what did we know when the trade arrived" (`aj(trades, books, on=[exchange, symbol, receipt_timestamp])`), latency, a "latest" that does not depend on replays |
| `exchange_timestamp` | the venue's own clock, NULL if the message has none | venue latency, cross-venue event time (venue clocks differ) |

`ingest_stats.timestamp` is the time the row was written (not a writer stamp).

The designated-timestamp `ASOF JOIN` is the as-recorded view: a book is stamped when the writer appends it, up to one
conflation interval (`books.interval_ms`) after its newest update was received, so it can be staler than what was known
when the trade arrived. The receipt join has no look-ahead (book receipt <= trade receipt) but only sees stored books.
In QuestDB re-key both sides before joining on receipt:
`SELECT * FROM (SELECT ... ORDER BY receipt_timestamp) TIMESTAMP(receipt_timestamp)` (the outer `SELECT *` is
required), then `ASOF JOIN ... ON (exchange, symbol)`.

## Delivery guarantees

Rows reach QuestDB exactly once for every row that reached the spool or QuestDB.

- **Spool.** The writer publishes each flush as one QWP frame into a store-and-forward spool (`QUESTDB_SF_DIR`, the
  volume `ingest-spool`, at most 2 GiB). QuestDB acknowledges frames; a frame stays in the spool until then. A QuestDB
  outage, a restart of QuestDB, and a restart or kill of the service therefore lose nothing that was published: the
  next start replays the spool (see "Start and stop"). The spool is bound to the sender id `ingest`: another sender id
  or a deleted volume does not replay it.
- **Duplicates.** (1) The same frame sent twice (after a reconnect or a spool replay, which may repeat frames that were
  committed but not yet recorded as acknowledged): same bytes, same stamps, so the tables' DEDUP collapses them
  (`trades`: `timestamp, exchange, symbol, trade_id`; the others `timestamp, exchange, symbol, receipt_timestamp`).
  (2) A venue resending trades on subscribe (Coinbase repeats `last_match`): the resend would get a new stamp, which
  DEDUP cannot see, so the writer's replay guard drops a trade whose id it already holds (the newest ids per
  instrument, seeded at start). Trades without a venue id get a unique `rx-...` id when received, so they are never
  NULL and never guarded.
- **A hard kill loses** the rows that had not yet been published to the spool: the batch being built and the queue,
  about one flush window (`INGEST_FLUSH`, 10 ms) normally, up to about 200 rows at 400 rows/s during a QuestDB outage
  ([WRITER.md](WRITER.md)). It loses nothing that was published. The spool's durability is `sf_durability=memory`:
  frames survive the death of the process (the operating system holds them), but a power loss or a
  crash of the host can lose the frames not yet written out (the client library documents it so).
- **Rejections.** A terminal rejection by QuestDB (schema mismatch, permission) replaces only the sender, with backoff
  1 s to 60 s; the spool keeps the rejected frames and replays them once the cause is fixed. Meanwhile the feeds keep
  running and rows wait in memory (100,000 rows), then in the queue (65,536 rows); beyond that new rows are dropped
  and counted in `ingest_stats.discarded` of their channel. The same happens when the spool is full or QuestDB stays
  away until it is.
- **A full spool disk** recovers by itself once QuestDB answers: the writer keeps 16 MiB in reserve next to the spool
  (`reserve.bin`), gives it up to send the old frames first, and takes new rows when the reserve is back. If something
  else fills the disk, free space there. While rows only wait in memory for over a minute the container is `unhealthy`.
- **A connection without acknowledgements.** With frames outstanding and no acknowledgement for 30 s the writer asks
  QuestDB a trivial HTTP question (`SELECT 1`, 1 s timeout, at most once every 5 s). If QuestDB answers, the connection
  is dead and the sender is replaced. If it does not, QuestDB is hung (paused, a long stall): the sender stays, so that
  every row still goes to the spool, the state is `reconnecting` and one warning is logged per episode. When
  acknowledgements resume the state returns to `live`; if QuestDB answers again but this connection stays silent, the
  sender is replaced then. A terminal rejection keeps the state `rejected` through the sender replacements until a
  frame is acknowledged again (the backoff also restarts only then), so the container turns `unhealthy` after 5
  minutes of rejection; a QuestDB outage alone never does.
- Measured with `tests/integration.py` against a disposable QuestDB (`kill -9` of the writer, QuestDB stopped and
  killed, terminal rejection and recovery): every stored id 1..M, no hole, no duplicate, stamps strictly rising
  ([WRITER.md](WRITER.md)).

## Spool

`QUESTDB_SF_DIR` (default `/var/spool/qdb`, volume `ingest-spool`) holds `sf-*` files for frames QuestDB has not
acknowledged, plus lock files and `reserve.bin` (16 MiB kept for a full disk) that always stay. An empty spool (no `sf-*` file) means everything published has been
confirmed; deleting the volume then loses nothing.
The files are in the subdirectory `ingest` (the sender id); a clean stop with QuestDB up leaves only `.lock` files.
`make rebuild` and `make clean` delete the volume.

## Data rules that must hold

- `amount` of a venue is stored as `size`, in base coin (`size_native` keeps the venue's number in `size_unit`).
- Hyperliquid is stored as `*-USDC-PERP`.
- `trades.trade_id` is never NULL.
- Binance and Bybit are WebSocket only (their REST endpoints are blocked from the host); Binance publishes 20 levels,
  so deeper depth buckets are lower bounds.
- Binance USD-M needs two routes (`/public` for the depth stream, `/market` for aggTrade): the wrong route accepts
  the subscription and stays silent.
- Coinbase keeps sending book updates and heartbeats during maintenance without matches: no trades is not a dead feed.
- A symbol the venue no longer lists is disabled alone (a refused one is only flagged, see below): it is logged, shows in `ingest_stats`
  (`state`, `detail`) and in `ingest check-config --online`. The instrument list (OKX contract sizes) is fetched at
  start, 2 tries with a 5 s timeout (at most about 11 s; it runs before any connection starts, so one slow venue holds
  the others back by that much). When it cannot be fetched, every symbol that needs it is disabled and the service
  starts without them; `detail` says that the list could not be fetched and is being retried. A background thread asks
  again (15 s, doubling to 5 min). When a list arrives that has a usable size for at least one of those symbols, the
  service stops gracefully like on SIGTERM with exit code 4 and the container's `restart: unless-stopped` starts it
  with the symbols enabled. A failed request, or a list without those symbols, never stops it, so there is no restart
  loop. Other disabled symbols (not in the list) stay disabled until a restart. A symbol the venue refuses on a
  subscribe is flagged `refused` in `detail`: it is not asked for again on that socket, the flag clears when data for it
  arrives or a later subscribe is confirmed, and the next connection subscribes it again.
- **A book that gets no snapshot** (the first subscribe, a resubscribe or a reconnect) within 15 s of its subscribe
  leaving the paced outbox is asked for again with the resubscribe backoff and counted in `book_errors`. This does not
  apply to venues whose book channel only sends snapshots (Binance, Hyperliquid, Bitstamp), to a symbol flagged
  `refused`, or to an instrument without a book stream. Every adapter sends unsubscribe then subscribe, in order, so a
  venue that still holds the subscription drops it and answers with a fresh snapshot.

## `ingest_stats`

One row per worker and channel every `stats_seconds` (10 s, `feeds.yaml` defaults). Worker `ingest`, channel `writer`
is the writer; every other worker is an exchange in lower case with one row per channel it runs (`trades`, `bbo`,
`books`, `liquidity`). `msgs`, `rows`, `skipped`, `rejections`, `discarded`, `resent` are cumulative, the rates are per
interval; `state` (`live`, `reconnecting`, `rejected`, ...), `last_live_age_s`, `reconnects`, `book_errors` and
`detail` (free text, e.g. `BTC-USD refused`, `BTC-USD subscribed, no data yet`, `disabled: ...`) say what is wrong. The view `ingest_health` is the
newest row per worker and channel; `notebooks/ingest_dashboard.py` shows it, `scripts/health_check.py` evaluates it.
The rows are written over HTTP, so they are lost while QuestDB is down.

Feed rows fill `delay_p50_ms` / `delay_p99_ms` (receipt delay) and `loop_lag_*` from their connection tasks (percentiles
of the interval's samples, see `src/app/report.rs`); the writer row fills `rejections`, `discarded`, `resent`,
`state` and the trades dropped by the replay guard (`skipped`, all exchanges together).

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `QUESTDB_HOST`, `QUESTDB_PORT` | `questdb`, `9000` | QuestDB (HTTP and QWP share the port) |
| `QUESTDB_TOKEN` | unset | bearer token, tenant mode only (`.env` `INGEST_TOKEN`, admin: the service creates the tables) |
| `QUESTDB_SF_DIR` | `/var/spool/qdb` | the spool |
| `FEEDS_CONFIG_DIR` | `/config` | folder with `feeds.yaml` and `exchanges/` (compose mounts `./config` read-only) |
| `INGEST_FLUSH` | `10ms` | `10ms` (any number of ms): the first row after a quiet interval goes out at once, later rows at most one flush per interval. `idle`: take everything queued, publish, repeat. Each flush is one WAL commit per table |
| `INGEST_ORDERBOOKS` | `1` | `0` / `false` / `no` / `off`: no `books` channel (no `orderbooks` rows; `bbo` and the liquidity metrics stay). `make health` follows it. Accepted: `1 true yes on` (or empty) and `0 false no off`; anything else stops the start |
| `QUESTDB_PARTITIONS` | built-in | partition size per table at CREATE, e.g. `orderbooks=5 MINUTES,bbo=15 MINUTES` (HOUR, DAY, WEEK, MONTH, YEAR, or 5, 10, 15, 20, 30 MINUTES); an existing table keeps its own, a mismatch is a warning. Empty = unset |
| `QUESTDB_RETENTION` | `3 DAYS` | TTL of `trades`, `perps_liquidity` and the views without their own; an existing table is altered once when it differs, and a TTL must be a whole number of partitions |
| `QUESTDB_BBO_TTL` | `1 DAYS` | TTL of `bbo` |
| `QUESTDB_SYMBOL_CAPACITY` | `16384` | symbol capacity of the `symbol` column: `bbo` is created with it, `trades` and `orderbooks` are raised to it when smaller (`exchange` keeps 256) |
| `INGEST_HEALTH_FILE` | `/tmp/ingest.health` | file the service refreshes every 5 s and `ingest healthcheck` reads |
| `RUST_LOG` | `info` | log level |

Retired: `QUESTDB_AUTO_FLUSH_MS`, `QUESTDB_FLUSH_MODE`, `PERP_VENUES`. A start with one of them set to a non-empty
value fails with a message naming the replacement (`INGEST_FLUSH`; `config/feeds.yaml`).

Limits of the container (compose): 3 CPUs, 1 GB, `stop_grace_period: 30s`. Defaults of the writer that have no
variable (queue 65,536 rows, pending 100,000, replay guard 20,000 ids per instrument, stall 30 s) are in
`src/writer/config.rs`.

## Tables the service creates

The `timestamp` column of every table is `TIMESTAMP_NS` except `ingest_stats`, whose `timestamp` is a microsecond `TIMESTAMP` (a push or TDS table over it would fail); all tables are WAL. The table list with partitions, TTLs and DEDUP keys
is in [CLAUDE.md](../../CLAUDE.md#schema); per-table notes: [orderbooks](../../docs/orderbooks.md),
[perps](../../docs/perps.md). The definitions are `src/schema/ddl.rs`.

## Troubleshooting

| Symptom | Look at | Likely cause |
|---|---|---|
| The container restarts at once | `make logs-ingest` | the config does not validate (all errors are listed: `make check-config`); a retired variable is set; a table has a `timestamp` that is not `TIMESTAMP_NS` (the process exits with code 3 at once and does not retry: drop that table and its views, or `make build_with_drop`) |
| Starts, then waits | logs: schema / spool / WAL steps | QuestDB not reachable; frames from the spool still being confirmed (bounded 60 s) |
| `docker compose ps` says unhealthy | `ingest healthcheck`, logs | writer rejected for over 5 minutes, rows waiting in memory for over a minute, no writer 10 minutes after the start, or the service loop dead; a QuestDB outage alone should not |
| One venue has no rows | `ingest_health`, `make check-config ARGS=--online` | `state` / `detail` of that worker and channel; the subscription accepted but silent (Binance wrong route); a refused symbol |
| `discarded` grows | `ingest_stats` channel `writer` | QuestDB down or rejecting for longer than the queue holds, or the spool is full |
| `rejections` > 0 | logs of the writer | schema mismatch of a table; fix the table, the spool replays the frames |
| A ticker or exchange does not show up | `docker compose restart ingest` | the config is read at start only |
| A worker in `ingest_health` that no longer exists | `ingest_stats` keeps 30 days | its rows age out; they are not live |
| Rows from before a restart appear twice | `trades` DEDUP keys | only if a wait at start ran into its bound (see "Start and stop"): the log says so |
