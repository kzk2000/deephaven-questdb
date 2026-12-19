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

## What the tests prove (`tests/integration.py`, unit tests in each module)

See the report of the work; every scenario checks: stored ids are 1..M without hole or duplicate, stamps strictly rise.
