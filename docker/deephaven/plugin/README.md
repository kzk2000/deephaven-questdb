# qdb-deephaven

QuestDB push subscriptions (the `qdb.pubsub` QuestDB plugin, see
[../../questdb/plugin/README.md](../../questdb/plugin/README.md)) as Deephaven tables, ingested in Java.
This is the Deephaven extension, three jars by function (below): `qdb-deephaven-push.jar` is the push-table part (it replaces polling with a push, and no Python is on the data path) and `qdb-deephaven-tds.jar` the Java TableDataService (a whole table of any size, history paged from QuestDB, new rows pushed).

```
QuestDB applies a txn -> qdb.pubsub pushes a QWP RESULT_BATCH -> QuestDbSubscription (Java thread)
  copies columns straight into Deephaven stream chunks -> StreamToBlinkTableAdapter
  -> updateGraph.requestRefresh(): the next cycle starts now, not at the next 250 ms tick
```

How it works: the QuestDB Java client (`QwpQueryClient`) subscribes on :9010 and hands each
`RESULT_BATCH` to `QuestDbSubscription`'s handler thread, which copies the columns (`QwpColumns`)
into Deephaven chunks of a `StreamPublisher`. A `StreamToBlinkTableAdapter` turns them into a blink
table, and `UpdateGraph.requestRefresh()` after each batch starts an update cycle immediately, so
`-DPeriodicUpdateGraph.targetCycleDurationMillis` (250 in compose) does not bound latency. The browser
sees the table through Barrage, whose minimum update interval is 100 ms in compose
(`-Dbarrage.minUpdateInterval=100`).

- `QuestDb.blink / ring / appendOnly(host, 9010, table, snapshot[, capacity][, where])` (Groovy/Java);
  `where` is a symbol filter from `QuestDb.symbolFilter(column, values...)`, applied in QuestDB.
  `snapshot` is `"15m"` (s|m|h|d), `"ALL"`, `"SINCE <ticks>"` or null (live only).
  - blink: only the rows of the current cycle; ring: the last `capacity` rows; append-only: every row (grows).
- Python: `data/deephaven/notebooks/lib/qdb_live.py`, `push_table(table, snapshot="15m", capacity=200_000, symbols=None)`:
  `capacity=0` is a blink table, `N` a ring table, `None` append-only.

  ```python
  from qdb_live import push_table
  trades = push_table("trades")                                  # ring, last 200k rows
  bbo = push_table("bbo", symbols=["BTC-USD"], capacity=50_000)
  last = trades.last_by(["exchange", "symbol"])                  # updates arrive as new rows (qdb_op = 1)
  ```
- `blink` tables of one key (host, port, table, snapshot, filter) share one live subscription per JVM, so a
  notebook re-run gets the same table back. `ring` and `appendOnly` start their own subscription on every
  call (a re-run gets its snapshot rows instead of an empty table; the old one runs until Deephaven releases
  its table). A subscription removes itself from the registry when it closes, so a closed one is never
  handed out again. `QuestDb.close(table)` closes every subscription of a table, `closeAll()` every one.
- **Reconnects by itself**: a subscription resubscribes `SINCE max(ts) - 5 s` and drops re-sent rows it
  already delivered (row hashes), so the table is exact across reconnects.
- **Schema check on every (re)subscribe.** The first batch of each connection (with or without rows) is
  matched against the table's definition by column name and type: an added column is ignored and the rest
  resumes exactly (a column added by ALTER used to shift the column indexes and misread the batch); a
  dropped or retyped column fails with `schema of <t> changed (a column was dropped or retyped); recreate the
  table` in `lastProblem` and the log. The subscription then closes: `QuestDb.isLive(table)` /
  `qdb_live.push_live(table)` turns False and the next `push_table` call subscribes again (the crossarb
  dashboard checks it on every re-run; test: `test/push_stopped.py`).
- **Stall watchdog.** A stream silent for `-Dqdb.stall.seconds` (default 30; 0 disables) is cancelled and
  resubscribed (hub stuck, half-open socket). Counters: `stalls`, `resubscribes`, `lastProblem`,
  `millisSinceLastBatch()` are fields / methods of `QuestDbSubscription`; `qdb_live.stats()` prints
  rows, batches, resubscribes and skippedOnResume per subscription.
- **Retries** back off 1, 2, 4, 8 s and stay at 8 s (`QuestDbSubscription.java`); the log gets an error line
  every 2^n consecutive failures from 16 (16, 32, 64, ...), otherwise a warning per failure.
- Types: numeric, bool, char, timestamps (as Instant), symbol and varchar (as String), DOUBLE[] / DOUBLE[][] (values are double[] / double[][] in a column typed Object, so cast in formulas: `((double[][])bids)[0][0]`; 3-D and deeper arrive flattened as double[]). Other types arrive as text.

## Credentials

With QuestDB access control on (qdb.acl), every (re)connect sends `Authorization: Bearer <token>`
from `QDB_TOKEN_FILE` (re-read each time, so a file refreshed before expiry keeps long-lived
subscriptions going) or `QDB_TOKEN` (`-Dqdb.token.file` / `-Dqdb.token` also work). A rejected
token fails `start` at once; a revoked grant ends the stream, which retries (1, 2, 4, 8 s, then every 8 s) and
resumes exactly (SINCE + row-hash dedup) when access returns. The TDS sends the same token on its schema read
(REST `table_columns()`, 5 s connect / 15 s request timeout), its page-read pool and HISTOGRAM connections.

## Layout: one jar per function

| Module (dir) | Jar | Package | Contents |
|---|---|---|---|
| `common/` | `qdb-deephaven-common.jar` | `qdb.deephaven.common` | shared public API: `PushStream` (connect, bearer token, `SUBSCRIBE`, reconnect backoff, stall watchdog; hands batches to a `Handler`), `QwpColumns` (QWP wire column -> Deephaven column), `ResumeDedup`, `QdbToken`, `ProgressMarkers`, `StreamErrors`, `FailureTracker`, `ArrivalLatency` |
| `push/` | `qdb-deephaven-push.jar` | `qdb.deephaven` | `QuestDb.blink/ring/appendOnly` and `QuestDbSubscription` (a `PushStream` feeding a `StreamToBlinkTableAdapter`); what `qdb_live.py` calls |
| `tds/` | `qdb-deephaven-tds.jar` | `qdb.deephaven.tds` | the Java TableDataService (`QuestDbTds`) |

`LatencyProbe` (a listener that measures row age in the test harness) is not in `common`: it lives in `test/src` and is built into the test-only `qdb-deephaven-testprobe.jar` (`build.sh` makes it, `test/run_dh.sh` adds it to the classpath; never on the production classpath). `push` and `tds` depend on `common` only, never on each other. Nothing needed package-private
access across the split: the members `push` uses are public in `common`.

## Build

The Deephaven image compiles this from source (`docker/deephaven/Dockerfile`: against the jars
of the base image's server plus QuestDB's Java client from Maven Central, modules in dependency order).
Outside Docker:

```
./build.sh <server-jetty-<v>/lib> questdb-client-<v>.jar     # -> target/qdb-deephaven-{common,push,tds}.jar
```

The Docker build runs `javac --release 25` (Deephaven 43.1 is Java 25; questdb-client 1.3.13) and the image sets
`EXTRA_CLASSPATH=/opt/qdb/qdb-deephaven-common.jar:/opt/qdb/qdb-deephaven-push.jar:/opt/qdb/qdb-deephaven-tds.jar:/opt/qdb/questdb-client.jar`.

Run Deephaven with `EXTRA_CLASSPATH` listing the three jars plus `questdb-client-<v>.jar`
(`test/run_dh.sh` does; `QDB_PLUGIN_JARS` overrides).

## Upgrading Deephaven or the QuestDB client

1. Bump `DEEPHAVEN_IMAGE` and/or `QDB_CLIENT_VERSION` in `docker/deephaven/Dockerfile`
   (Current: Deephaven 43.1, Java 25, questdb-client 1.3.13. `JDK_IMAGE` must be at least the Java of the Deephaven image, and `javac --release` in the
   Dockerfile / `build.sh` the same: 25 since Deephaven 43.0, which moved to a Java 25 base).
2. `docker compose build deephaven`. Compile errors point at moved APIs; the jars use:
   - **Deephaven, `push` jar**: `StreamPublisher` / `StreamConsumer`, `StreamToBlinkTableAdapter`,
     `StreamChunkUtils`, `UpdateGraph.requestRefresh`, `ExecutionContext`, `RingTableTools`,
     `BlinkTableTools`, `ArrayBackedColumnSource.BLOCK_SIZE`.
   - **Deephaven, `common` jar**: `InstrumentedTableUpdateListenerAdapter` (`ArrivalLatency`; the test-only `LatencyProbe` also uses it), `ColumnDefinition` / `TableDefinition`,
     chunk types (`WritableChunk`, `WritableObjectChunk`, ...), fastutil, HdrHistogram, the engine logger.
   - **QuestDB client** (`common`: `PushStream`, `QwpColumns`): `QwpQueryClient` (`newPlainText`, `withBearerToken`, `execute`, `cancel`),
     `QwpColumnBatchHandler`, `QwpColumnBatch` (typed getters, `arrayRowAddr`), `QwpConstants`
     wire type codes. A new wire type shows up as a String column until mapped in `QwpColumns`.
   (43.1: every API above compiled unchanged on Java 25; `sun.misc.Unsafe` use in `QwpColumns`
   only logs removal deprecation warnings, JDK 25 still allows it.)
3. Re-run the latency/exactness harness in `test/` (`fresh.sh`, `measure.sh`, `verify.py`).

## Measured

Historical setup (the first table; 2026-10): Deephaven 42.6 (server-jetty, JDK 25) and QuestDB 10.0.1 + qdb.pubsub in Docker, 2 vCPU.
Latency is the age of each row (now minus its timestamp) when a Deephaven listener sees it;
the timestamp is set when the row is created. The table has 300 rows/s, trades schema,
DEDUP keys, and 1 % exact re-sends.

| Deephaven refresh | client flush | arrival from QuestDB p50 / p99 | seen in Deephaven p50 / p99 |
|---|---|---|---|
| requestRefresh on push | 2 ms | 2.9 / 46 ms | 3.2 / 50 ms |
| requestRefresh on push | 10 ms | 6.3 / 36 ms | 6.8 / 62 ms |
| requestRefresh on push | 100 ms | 55 / 107 ms | 59 / 133 ms |
| cycle-paced, 250 ms | 100 ms | 55 / 104 ms | 182 / 335 ms |
| cycle-paced, 100 ms | 100 ms | 54 / 105 ms | 111 / 190 ms |

On 43.1 (2026-12-05, QuestDB 10.1.0, a later run on the same harness, 300 rows/s, p50 / p99 seen in Deephaven, 43.1 vs 42.7 side by side): 58 / 108 ms vs 59 / 109 ms at a 100 ms flush, 10.4 / 31 ms vs 10.7 / 32 ms at a 10 ms flush.

Deephaven adds about 0.3–3 ms on top of the push.

Exactness (`test/verify.py` diffs Deephaven against QuestDB): every run matched exactly, with
the same keys, no duplicates and the same values. That includes 100k rows at 5k rows/s, and a
QuestDB restart mid-stream (4 resubscribes; 1,501 re-sent rows dropped; 0 lost).

`test/`: `run_dh.sh`, an app-mode Groovy script (`app.d/`), `trades_ingest.py`,
`fresh.sh` (recreate the table and restart Deephaven), `measure.sh`, `matrix.sh`, `verify.py` and
`resume.py` (ALTER ADD COLUMN mid-stream: resubscribe and resume with exact rows and values; the registry
rules above; ALTER DROP COLUMN is reported; uses throwaway `test_dh_resume*` tables; `DH_PORT` /
`QDB_HTTP_PORT` / `QDB_ILP_PORT` point it at a disposable Deephaven + QuestDB, where Deephaven's host
`questdb` is the disposable QuestDB).
`verify.py`, `fresh.sh`, `measure.sh` and `trades_ingest.py` read `QDB_HTTP` (QuestDB REST base URL, default
`http://localhost:9000`) and `QDB_WORK` (directory shared with the Deephaven JVM for the command, report and
dump files, default `/tmp`; the Groovy app reads it as `-Dqdb.work`, and `-Dqdb.pubsub.port` / `-Dqdb.host`
select the subscription). To verify a disposable pair: mount `test/app.d` as the application dir and a host
directory as `-Dqdb.work`, run `trades_ingest.py` with `QDB_HTTP` set, then `QDB_HTTP=... QDB_WORK=... python verify.py`.

## Java TableDataService (`qdb-deephaven-tds.jar`)

`qdb_live.tds_table(table, history_seconds=600, settle_ms=None, symbols=None, ...)` is the default live
table for a whole QuestDB table. Plan and status: [docs/plans/java-tds.md](../../../docs/plans/java-tds.md).

```python
from qdb_live import tds_table
trades = tds_table("trades", history_seconds=600, symbols=["BTC-USD"])
trades.stats()   # dict: size, late_rows, missing_rows, settle_ms, lag_ms, ...
```

**Lifetime.** One instance per (host, ports, table, symbol filter, every option): the same call returns the same
table (a notebook re-run), another option starts another one, kept until `tds_close(table)` (Deephaven gives no
safe release point). A failure no retry fixes (table dropped or recreated, schema change, more than
`max_late_rows` late rows) fails the Deephaven table, stops the stream (no resubscribing), the fold timer and the
pool, and removes the instance: the next `tds_table` call starts a working one. Outages (QuestDB restart, network)
are retried as before. Run `test/tds_lifecycle.py` for this against a disposable stack.

**What it serves.** Deephaven's TableDataService addresses rows by position, fetches each column lazily at
different moments, re-reads pages it dropped and ignores a size that shrinks. So the table is a sequence of
positions that never move and never shrink (`LiveIndex`): history below the start watermark is counted once
with `HISTOGRAM` (exact, pinned to one transaction) and cut into segments whose row counts are frozen when
published; rows from `SUBSCRIBE t SINCE w0 [WHERE ...] PROGRESS` are folded into the index on the receiving
thread, then `location.handleUpdate` + `UpdateGraph.requestRefresh()` run on the same thread (no executor hop).
A page below the hot tail is one QuestDB range query trimmed to the frozen counts of its segments
(`PageReader`: it reads the applied txn after the fetch, waits for the stream, refits). A newly visible row is
always in RAM.

- **History.** `history_seconds` bounds how far back the table starts (`None` / negative = the whole table).
  QuestDB's TTL can drop a partition under a published row: re-read, that row is served as a null row and
  counted in `missing_rows` (only its own segment is affected; the first such page logs one WARN). The table
  keeps all rows since it started, so on `orderbooks` (TTL 1 hour) this happens about an hour after start
  whatever `history_seconds` is: formulas over object / array columns must be null-safe, e.g.
  `best_bid = bids == null ? NULL_DOUBLE : bids[0][0]` (an unguarded `bids[0][0]` throws a
  NullPointerException and the grid cannot open the table). Regression check: `test/tds/ttl_drop.py`; a clean
  head (one location per partition, removed with it) is an open item in `docs/plans/java-tds.md`.
- **Watermark and settle.** Rows below the watermark W are published, W = min(`now - settle`, newest pushed
  timestamp + 1) (`LiveIndex.Config.streamWatermark`, on by default). The second term matters: the shared writer
  stamps `trades`, `orderbooks`, `bbo` and `perps_liquidity` from one clock in commit order, so a later commit never
  holds an older stamp, but W = `now` alone ran ahead of the rows the writer had stamped since its last flush and
  made them late in the next commit (2026-12-13, e2e, same stream side by side: 1,785 / 356 / 331 late rows on
  trades / orderbooks / bbo in 6 min with W = `now`, settle raised to 100-160 ms; 0 / 0 / 0 with the stream
  watermark, settle stays 0). `qdb_live.tds_table` defaults to `settle_ms=0` for every table. A table stamped by
  something else (several client clocks, an exchange clock) needs a settle of at least its lateness.
- **Late rows** (a row arriving below the watermark) are appended at the end, kept in RAM, never evicted, and
  bounded by `max_late_rows` (default 1,000,000); past it the table fails with an error that names the settle
  and the raises. `late_rows` in `stats()` is 0 with one writer clock. A safety net raises the settle (to
  max(2x, 1.25 x the largest lag), capped by `settle_cap_ms`, 2 s; a WARN line) when more than 100 late INSERT
  rows arrive within 10 s, and lowers it back to `settle_ms` after 60 s without a late row (an INFO line;
  `settle_lowers` in stats). If the lateness returns, the next lowering waits twice as long (up to 64 min), so a
  table that really is late ends at its raised settle instead of logging every minute.
- **Updates and upserts** arrive as change-log rows (`qdb_op` 1 / 2): `last_by(keys)` gives current values. A
  late UPSERT into an evicted range is decided locally by the key store (`KeyStore`: 64-bit key hashes per hour
  bucket, ~11 bytes per row, `key_horizon_seconds` = 6 h); one older than its coverage fails the table with a
  "Resync" error.
- **Start order is an invariant** (`QuestDbTds.start`, `HistoryIndex.Counter`): SUBSCRIBE first (txn T0), then the
  key load, then HISTOGRAM (f0 >= T0); pushed rows below w0 with `seq <= f0` are dropped as already counted.
- `symbols=` filters the stream, the history counts (`HISTOGRAM ... WHERE`), the key load and the pages.
- A dropped or recreated table ends the stream ("table dropped or recreated"): `QuestDbTds` fails the table
  ("re-create the live table") instead of serving old positions.
- **PROGRESS** markers end cold-read waits (`progress=True` is the default; `read_wait_timeouts` in stats counts
  waits that still timed out). The TDS needs a `qdb.pubsub` that has `PROGRESS` and `HISTOGRAM ... WHERE`; there
  is no older-plugin fallback.
- `stats()` keys (`QuestDbTds.statsJson`): table, where, size, late_rows, unattributed, unresolved_keys,
  extra_rows, missing_rows, lag_ms, settle_ms, settle_raises, settle_lowers, pending_rows, hot_rows, segments, key store
  counters, progress and read counters, failure.

Files: core (no Deephaven or QuestDB types, tested by `tds/test.sh`): `LiveIndex`, `HistoryIndex`, `KeyStore`,
`PageReader`, `TotalOrder`, `Chunks`; integration: `QuestDbTds` (entry, start, page reads), `TdsLocations`,
`ChunkBatch`, `Layout` / `Cells`, `QdbClients` (pooled QWP query clients), `TdsSchema`, `TdsHops`. The Deephaven
side mirrors `PythonTableDataService` (`PartitionAwareSourceTable` + `AbstractTableLocationProvider` /
`AbstractTableLocation` / `AbstractColumnLocation` + `AppendOnlyFixedSizePageRegion*`). Tests: `tds/test.sh`
(CI job `tds`; runs itself in `eclipse-temurin:25-jdk` when there is no JDK 25) and the live harness
`test/tds/` (`feed.py`, `app.d/tds.groovy` = TDS and `QuestDb.blink` side by side with listeners, `check.py` /
`check_books.py` exactness, `browser_hop.js`).

## Which Deephaven read path

| Path | Use it for | Latency |
|---|---|---|
| `qdb_live.push_table` (push jar) | recent rows of one table, ticking tables, filtered symbols | a few ms to tens of ms (table above) |
| `qdb_live.tds_table` (tds jar) | the whole table of any size, paged from QuestDB, exact, new rows pushed | the same as a push table: receipt -> listener p50 42-46 / p99 ~110 ms on trades, orderbooks, bbo (2026-12-13, e2e; [docs/performance.md](../../../docs/performance.md)) |
| `qdb_feed.feed_query` / `feed_table` | views, `LATEST ON`, aggregates, dashboards (small state tables) | ~0.25 s, polls |

Push needs the `qdb.pubsub` port (9010) and cannot read materialized views (they rewrite rows).
