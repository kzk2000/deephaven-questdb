# qdb-deephaven

QuestDB push subscriptions (the `qdb.pubsub` QuestDB plugin) as Deephaven tables, ingested in Java.

```
QuestDB applies a txn -> qdb.pubsub pushes a QWP RESULT_BATCH -> QuestDbSubscription (Java thread)
  copies columns straight into Deephaven stream chunks -> StreamToBlinkTableAdapter
  -> updateGraph.requestRefresh(): the next cycle starts now, not at the next 250 ms tick
```

- `QuestDb.blink / ring / appendOnly(host, 9010, table, snapshot[, capacity])` (Groovy/Java), or `python/qdb_java.py` (`push_table`).
- One subscription per table per JVM. It reconnects by itself: it resubscribes `SINCE max(ts) - 5 s` and drops re-sent rows it already delivered.
- Types: numeric, bool, char, timestamps (as Instant), symbol and varchar (as String), DOUBLE[] / DOUBLE[][] (as double[] / double[][]). Other types arrive as text.

## Credentials

With QuestDB access control on (qdb.acl), every (re)connect sends `Authorization: Bearer <token>`
from `QDB_TOKEN_FILE` (re-read each time, so a file refreshed before expiry keeps long-lived
subscriptions going) or `QDB_TOKEN` (`-Dqdb.token.file` / `-Dqdb.token` also work). A rejected
token fails `start` at once; a revoked grant ends the stream, which retries every second and
resumes exactly (SINCE + row-hash dedup) when access returns.

## Build

The Deephaven image compiles this from source (`docker/deephaven/Dockerfile`: against the jars
of the base image's server plus QuestDB's Java client from Maven Central). Outside Docker:

```
./build.sh <server-jetty-<v>/lib> questdb-client-<v>.jar     # -> target/qdb-deephaven.jar
```

Run Deephaven with `EXTRA_CLASSPATH=qdb-deephaven.jar:questdb-client-<v>.jar`.

## Upgrading Deephaven or the QuestDB client

1. Bump `DEEPHAVEN_IMAGE` and/or `QDB_CLIENT_VERSION` in `docker/deephaven/Dockerfile`
   (`JDK_IMAGE` must be at least the Java of the Deephaven image, and `javac --release` in the
   Dockerfile / `build.sh` the same: 25 since Deephaven 43.0, which moved to a Java 25 base).
2. `docker compose build deephaven`. Compile errors point at moved APIs; the plugin uses:
   - **Deephaven**: `StreamPublisher` / `StreamConsumer`, `StreamToBlinkTableAdapter`,
     `StreamChunkUtils`, `UpdateGraph.requestRefresh`, `ExecutionContext`, `RingTableTools`,
     `BlinkTableTools`, `InstrumentedTableUpdateListenerAdapter`, `ArrayBackedColumnSource.BLOCK_SIZE`,
     chunk types (`WritableChunk`, `WritableObjectChunk`, ...), fastutil, HdrHistogram.
   - **QuestDB client**: `QwpQueryClient` (`newPlainText`, `withBearerToken`, `execute`, `cancel`),
     `QwpColumnBatchHandler`, `QwpColumnBatch` (typed getters, `arrayRowAddr`), `QwpConstants`
     wire type codes. A new wire type shows up as a String column until mapped in `QwpColumns`.
   (43.1: every API above compiled unchanged on Java 25; `sun.misc.Unsafe` use in `QwpColumns`
   only logs removal deprecation warnings, JDK 25 still allows it.)
3. Re-run the latency/exactness harness in `test/` (`fresh.sh`, `measure.sh`, `verify.py`).

## Measured

Setup: Deephaven 42.6 (server-jetty, JDK 25) and QuestDB 10.0.1 + qdb.pubsub in Docker, 2 vCPU.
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

On 43.1 (QuestDB 10.1.0, 300 rows/s, p50 / p99 seen in Deephaven, 43.1 vs 42.7 side by side): 58 / 108 ms vs 59 / 109 ms at a 100 ms flush, 10.4 / 31 ms vs 10.7 / 32 ms at a 10 ms flush.

Deephaven adds about 0.3–3 ms on top of the push.

Exactness (`test/verify.py` diffs Deephaven against QuestDB): every run matched exactly, with
the same keys, no duplicates and the same values. That includes 100k rows at 5k rows/s, and a
QuestDB restart mid-stream (4 resubscribes; 1,501 re-sent rows dropped; 0 lost).

`test/`: `run_dh.sh`, an app-mode Groovy script (`app.d/`), `trades_ingest.py`,
`measure.sh`, `matrix.sh` and `verify.py`.
