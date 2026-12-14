# qdb-deephaven

QuestDB push subscriptions (the `qdb.pubsub` QuestDB plugin, see
[../../questdb/plugin/README.md](../../questdb/plugin/README.md)) as Deephaven tables, ingested in Java.
This is the Deephaven extension, three jars by function (below): `qdb-deephaven-push.jar` is the push-table part: it replaces polling with a push, and no Python is on the data path.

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
- Python: `data/deephaven/notebooks/lib/qdb_java.py`, `push_table(table, snapshot="15m", capacity=200_000, symbols=None)`:
  `capacity=0` is a blink table, `N` a ring table, `None` append-only.

  ```python
  from qdb_java import push_table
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
  table` in `lastProblem` and the log.
- **Stall watchdog.** A stream silent for `-Dqdb.stall.seconds` (default 30; 0 disables) is cancelled and
  resubscribed (hub stuck, half-open socket). Counters: `stalls`, `resubscribes`, `lastProblem`,
  `millisSinceLastBatch()` are fields / methods of `QuestDbSubscription`; `qdb_java.stats()` prints
  rows, batches, resubscribes and skippedOnResume per subscription.
- **Retries** back off 1, 2, 4, 8 s and stay at 8 s (`QuestDbSubscription.java`); the log gets an error line
  every 2^n consecutive failures from 16 (16, 32, 64, ...), otherwise a warning per failure.
- Types: numeric, bool, char, timestamps (as Instant), symbol and varchar (as String), DOUBLE[] / DOUBLE[][] (values are double[] / double[][] in a column typed Object, so cast in formulas: `((double[][])bids)[0][0]`; 3-D and deeper arrive flattened as double[]). Other types arrive as text.

## Credentials

With QuestDB access control on (qdb.acl), every (re)connect sends `Authorization: Bearer <token>`
from `QDB_TOKEN_FILE` (re-read each time, so a file refreshed before expiry keeps long-lived
subscriptions going) or `QDB_TOKEN` (`-Dqdb.token.file` / `-Dqdb.token` also work). A rejected
token fails `start` at once; a revoked grant ends the stream, which retries (1, 2, 4, 8 s, then every 8 s) and
resumes exactly (SINCE + row-hash dedup) when access returns.

## Layout: one jar per function

| Module (dir) | Jar | Package | Contents |
|---|---|---|---|
| `common/` | `qdb-deephaven-common.jar` | `qdb.deephaven.common` | shared public API: `PushStream` (connect, bearer token, `SUBSCRIBE`, reconnect backoff, stall watchdog; hands batches to a `Handler`), `QwpColumns` (QWP wire column -> Deephaven column), `ResumeDedup`, `QdbToken`, `ArrivalLatency`, `LatencyProbe` |
| `push/` | `qdb-deephaven-push.jar` | `qdb.deephaven` | `QuestDb.blink/ring/appendOnly` and `QuestDbSubscription` (a `PushStream` feeding a `StreamToBlinkTableAdapter`); what `qdb_java.py` calls |
| `tds/` | `qdb-deephaven-tds.jar` | `qdb.deephaven.tds` | the Java TableDataService (`QuestDbTds`) |

`push` and `tds` depend on `common` only, never on each other. Nothing needed package-private
access across the split: the members `push` uses are public in `common`.

## Build

The Deephaven image compiles this from source (`docker/deephaven/Dockerfile`: against the jars
of the base image's server plus QuestDB's Java client from Maven Central, modules in dependency order).
Outside Docker:

```
./build.sh <server-jetty-<v>/lib> questdb-client-<v>.jar     # -> target/qdb-deephaven-{common,push,tds}.jar
```

The Docker build runs `javac --release 25` (Deephaven 43.1 is Java 25; questdb-client 1.3.12) and the image sets
`EXTRA_CLASSPATH=/opt/qdb/qdb-deephaven-common.jar:/opt/qdb/qdb-deephaven-push.jar:/opt/qdb/qdb-deephaven-tds.jar:/opt/qdb/questdb-client.jar`.

Run Deephaven with `EXTRA_CLASSPATH` listing the three jars plus `questdb-client-<v>.jar`
(`test/run_dh.sh` does; `QDB_PLUGIN_JARS` overrides).

## Upgrading Deephaven or the QuestDB client

1. Bump `DEEPHAVEN_IMAGE` and/or `QDB_CLIENT_VERSION` in `docker/deephaven/Dockerfile`
   (Current: Deephaven 43.1, Java 25, questdb-client 1.3.12. `JDK_IMAGE` must be at least the Java of the Deephaven image, and `javac --release` in the
   Dockerfile / `build.sh` the same: 25 since Deephaven 43.0, which moved to a Java 25 base).
2. `docker compose build deephaven`. Compile errors point at moved APIs; the jars use:
   - **Deephaven, `push` jar**: `StreamPublisher` / `StreamConsumer`, `StreamToBlinkTableAdapter`,
     `StreamChunkUtils`, `UpdateGraph.requestRefresh`, `ExecutionContext`, `RingTableTools`,
     `BlinkTableTools`, `ArrayBackedColumnSource.BLOCK_SIZE`.
   - **Deephaven, `common` jar**: `InstrumentedTableUpdateListenerAdapter` (`LatencyProbe`), `ColumnDefinition` / `TableDefinition`,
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

On 43.1 (QuestDB 10.1.0, a later run on the same harness, 300 rows/s, p50 / p99 seen in Deephaven, 43.1 vs 42.7 side by side): 58 / 108 ms vs 59 / 109 ms at a 100 ms flush, 10.4 / 31 ms vs 10.7 / 32 ms at a 10 ms flush.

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

## Java TableDataService (`qdb-deephaven-tds.jar`, phase 1)

Phase 1 (plan and status: [docs/plans/java-tds.md](../../../docs/plans/java-tds.md)):

- Python: `qdb_java.tds_table(t, history_seconds=600, settle_ms=None, symbols=None, progress=True,
  key_horizon_seconds=21600, ...)`. `.stats()` returns a dict.
- `symbols=` filters the stream, the history counts, the key load and the pages.
- Late upserts are decided by an in-RAM key store (`KeyStore`, about 11 bytes per row over 6 h). Older ones
  fail the table with a resync error.
- A settle safety net raises the settle when rows keep arriving late.
- PROGRESS markers end cold-read waits. Push tables opt in with `-Dqdb.progress=true`.

Phase 0 notes:

`QuestDbTds.live(host, 9000, 9010, table, opts)` (Python: `qdb_java.tds_table`): history below the start
watermark is counted once with `HISTOGRAM` (pinned to one txn) and paged from QuestDB with range queries; rows
from `SUBSCRIBE t SINCE W0` go through `LiveIndex.push` on the receiving thread, then
`location.handleUpdate(flat(size))` + `UpdateGraph.requestRefresh()` on the same thread (settle 0, no executor
hop). Cold pages use `PageReader.read` (applied txn after the fetch, wait for the stream, refit; waits that
time out count in `read_wait_timeouts`). The Deephaven side mirrors `PythonTableDataService`
(`PartitionAwareSourceTable` + `AbstractTableLocationProvider` / `AbstractTableLocation` /
`AbstractColumnLocation` + `AppendOnlyFixedSizePageRegion*`). Files: `QuestDbTds` (entry, start, page reads),
`TdsLocations`, `ChunkBatch` (RowBatch over chunks), `Layout` / `Cells` (order, keys), `QdbClients` (pooled QWP
query clients), `TdsSchema`, `TdsHops` (per-hop latency). Harness: `test/tds/` (`feed.py`, `app.d/tds.groovy` =
TDS and `QuestDb.blink` side by side with listeners, `check.py` / `check_books.py` exactness, `browser_hop.js`).

## Which Deephaven read path

| Path | Use it for | Latency |
|---|---|---|
| `qdb_java.push_table` (this plugin) | recent rows of one table, ticking tables, filtered symbols | a few ms to tens of ms (table above) |
| `qdb_backend.create_live_table` (TableDataService) | the whole table of any size, paged from QuestDB, exact | median ~0.4-0.6 s (polls every 50 ms, 0.3 s settle) |
| `qdb_hybrid.create_hybrid_table` | larger-than-RAM history plus a pushed tail | push for the tail |
| `qdb_feed.feed_query` / `feed_table` | views, `LATEST ON`, aggregates, dashboards (small state tables) | ~0.25 s, polls |

Push needs the `qdb.pubsub` port (9010) and cannot read materialized views (they rewrite rows).

## Java TDS settle

The Java TDS core (`tds/`, `LiveIndex`) publishes rows below `now - settle`. A table with client-stamped
timestamps (`trades`, receipt time) needs `settle >= its lateness` (0.3 s measured); a table stamped by the writer
in commit order (`orderbooks`, `bbo`: server timestamps) runs at settle 0. Rows that still arrive late are kept in
RAM and fail the table past `maxLateRows` (the error says so). Start the SUBSCRIBE before the HISTOGRAM that counts
history. Tests: `tds/test.sh` (CI job `tds`).
