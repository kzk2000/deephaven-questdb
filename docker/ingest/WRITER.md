# Writer, schema and stats

Modules: `writer/` (the only QWP sender), `schema/` (DDL), `stats.rs` (`ingest_stats` rows over HTTP), `sql.rs`, `time.rs`.
Design and the code map are in the module docs (`src/writer/mod.rs`); this file keeps what was measured.

## Manual progress mode (`qwp_ws_progress=manual`), measured against QuestDB 10.3.0

| Question | Result |
|---|---|
| Idle CPU | 0 ms in 20 s. The background runner (default) used 1100 ms in 20 s (5.5 % of a core). |
| QuestDB stopped 12-25 s, then started | `flush` stays at tens of microseconds (rows go to the spool); `drive_once` sleeps one reconnect backoff (300-375 ms with backoff 50..250 ms) per call and returns `true`. A loop `while drive_once()` therefore blocks for the whole outage: the writer ends a drive turn after a call that took more than 20 ms. After the start the spool replays; counts equal, no duplicate. |
| QuestDB paused (hung, TCP up) 20 s | No blocking at all (longest drive 0.6 ms, flush 73 us); all rows arrive after the unpause. Longer than the stall time (30 s without acknowledgement, frames outstanding): the writer asks `SELECT 1` over HTTP (1 s timeout, at most every 5 s). No answer: QuestDB is hung, the sender is kept and rows keep going to the spool (a new sender cannot connect to a paused QuestDB, and without one nothing is published). An answer: the connection is dead, replace the sender. Covered by unit tests with a fake wire; the 20 s run is the only one against a real QuestDB. |
| A write on a full socket | The sender's socket is blocking with a write timeout of 30 s that the QWP connection string cannot change (`request_timeout` needs the client's HTTP feature). A `drive_once` that must write a frame while QuestDB reads nothing and the kernel's send buffer is full therefore blocks the writer thread for up to 30 s, once; the write then fails and the sender reconnects. Reads and the polling of acknowledgements are non-blocking. Rows queue meanwhile (65,536), then are `discarded`. Not seen in a run: it needs MiB of unread frames. |
| Terminal rejection (schema mismatch) | `flush` fails from then on, `must_close()` is true. A new sender with the same `sf_dir` / `sender_id` replays the rejected frames once the table is fixed. |
| Build while QuestDB is down | Manual mode cannot connect in the background: `initial_connect_retry=async` is refused. The build blocks for `reconnect_max_duration_millis` (we use 2 s, `Config::connect_budget`) and fails; the writer retries with its backoff. The same key does not limit a reconnect of an established connection (25 s outage with 3 s budget survived). |

Limits during an outage: the sender retries a lost connection without limit (the stall rule ignores a sender whose
reconnect attempts keep growing; it only replaces a connection that is up and silent, and only when QuestDB answers).
After a terminal rejection a rebuilt sender on the existing spool reports the acknowledgement its predecessor got: the
first status of a connection is its baseline, and only a later acknowledgement counts as progress (backoff reset, state
back from `rejected`). Frames go to the spool, capped by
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
