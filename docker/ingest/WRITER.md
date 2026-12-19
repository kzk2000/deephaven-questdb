# Writer, schema and stats

Modules: `writer/` (the only QWP sender), `schema/` (DDL), `stats.rs` (`ingest_stats` rows over HTTP), `sql.rs`, `time.rs`.
Design and the code map are in the module docs (`src/writer/mod.rs`); this file keeps what was measured.

## Manual progress mode (`qwp_ws_progress=manual`), measured against QuestDB 10.3.0

| Question | Result |
|---|---|
| Idle CPU | 0 ms in 20 s. The background runner (default) used 1100 ms in 20 s (5.5 % of a core). |
| QuestDB stopped 12-25 s, then started | `flush` stays at tens of microseconds (rows go to the spool); `drive_once` sleeps one reconnect backoff (300-375 ms with backoff 50..250 ms) per call and returns `true`. A loop `while drive_once()` therefore blocks for the whole outage: the writer ends a drive turn after a call that took more than 20 ms. After the start the spool replays; counts equal, no duplicate. |
| QuestDB paused (hung, TCP up) 20 s | No blocking at all (longest drive 0.6 ms, flush 73 us); all rows arrive after the unpause. A dead half-open connection is caught by our stall rule (no acknowledgement for 30 s with frames outstanding: replace the sender). |
| Terminal rejection (schema mismatch) | `flush` fails from then on, `must_close()` is true. A new sender with the same `sf_dir` / `sender_id` replays the rejected frames once the table is fixed. |
| Build while QuestDB is down | Manual mode cannot connect in the background: `initial_connect_retry=async` is refused. The build blocks for `reconnect_max_duration_millis` (we use 2 s, `Config::connect_budget`) and fails; the writer retries with its backoff. The same key does not limit a reconnect of an established connection (25 s outage with 3 s budget survived). |

Limits during an outage: the sender retries a lost connection without limit (the stall rule ignores a sender whose
reconnect attempts keep growing; it only replaces a connection that is up and silent). Frames go to the spool, capped by
`sf_max_total_bytes` (`Config::spool_max_bytes`, 2 GiB, set explicitly; questdb-rs would use 10 GiB). When the spool is
full a publish waits `sf_append_deadline` (30 s, library default), fails, rows wait in the batch (`max_pending`), then
in the queue, then are dropped and counted `discarded`. A plain connection failure is retried within 5 s
(`connect_backoff_max`), a terminal rejection waits up to 60 s. Stop is a flag seen in every branch of the loop and
bounded by `stop_timeout` (20 s); rows not published are logged.

## Flush policy (400 rows/s over four tables, 20 s warm-up, 60 s measured, QuestDB with the live limits: 6 CPUs, host load 7-26)

| policy | frames/s | commits/s | append->visible p50 / p99 / p99.9 ms | writer thread CPU | QuestDB CPU |
|---|---|---|---|---|---|
| idle (flush when the queue runs empty) | 545 | 434 | 20.4 / 107 / 216 | 2.9 % | 368 % |
| 5 ms | 241 | 327 | 14.2 / 57 / 77 | 2.5 % | 511 % |
| **10 ms (default)** | 130 | 234 | 16.0 / 42 / 67 | 1.9 % | 513 % |
| 25 ms | 53 | 128 | 22.2 / 45 / 63 | 1.4 % | 436 % |
| 50 ms | 26 | 72 | 37.4 / 79 / 125 | 1.1 % | 360 % |

Latency from the pass with two observers polling every 10 ms (they add their own load; the observation itself costs
about 5 ms). CPU columns from the passes with the previous window and no observer (second pass, 10 ms 583 % and 25 ms
381 %): QuestDB CPU does not follow commits/s cleanly on this loaded host, so it is a rough guide only. All runs
accepted every row sent (the earlier missing rows were trades dropped by the replay guard, since the probe reused
trade ids). 10 ms keeps p99 lowest; tighter windows cost more commits for no gain, wider ones add their window to the
latency.

## What the tests prove (`tests/integration.py`, unit tests in each module)

See the report of the work; every scenario checks: stored ids are 1..M without hole or duplicate, stamps strictly rise.
