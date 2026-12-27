# Measured numbers

Every number was measured on this stack on the date given (12-core host) and is not a guarantee. "2026-12" means
the December 2026 shared-writer work (day not recorded); "undated" means before 2026-12-13 with no date kept. Only
measurements that explain a current setting or design are kept here; the settings themselves are described in the
guides, which link to this page. Rows dated before 2026-12-19 were measured with the earlier Python ingest (50 ms
flush, per-exchange worker processes); the next table compares it with the Rust ingest (`INGEST_FLUSH` 10 ms).

## Rust ingest vs the previous Python ingest (2026-12-19)

Disposable e2e stack, live feeds of all eight exchanges, QuestDB 10.3.0, `docker/e2e/latency_run.sh`. Receipt ->
Deephaven TDS listener, p50 / p99 in ms. The Rust window is 3 minutes after 30 s of warm-up.

| Table | Python | Rust |
|---|---|---|
| `trades` | 61 / 127 | 54 / 122 |
| `bbo` | 55 / 131 | 48 / 127 |
| `orderbooks` | 62 / 131 | 38 / 121 |
| `perps_liquidity` | 67 / 137 | 54 / 128 |

The Rust service used 0.03 cores (30 s right after the window). Almost all of the remaining time is QuestDB's commit
and the push: receipt -> writer stamp is below 1 ms at p50. A row became readable by a SQL query at p50 35-52 ms.

## End-to-end latency

| What | Result | Date, setup |
|---|---|---|
| Rows visible in QuestDB after the tick | ~20-150 ms (QWP); ILP/HTTP defaults ~560 ms median | undated |
| Deephaven push table, receipt -> listener | ~3 ms p50 at a 2 ms producer flush | 2026-10, test QuestDB, 300 rows/s |
| Push table seen in Deephaven p50 / p99 (flush 2 / 10 / 100 ms) | 3.2 / 50, 6.8 / 62, 59 / 133 ms | 2026-10: Deephaven 42.6, QuestDB 10.0.1, 2 vCPU, 300 rows/s, 1 % exact re-sends |
| Same, cycle-paced instead of `requestRefresh` (250 ms / 100 ms cycle, 100 ms flush) | 182 / 335 and 111 / 190 ms | same |
| Deephaven 43.1 vs 42.7 side by side (p50 / p99 seen in Deephaven) | 58 / 108 vs 59 / 109 ms at a 100 ms flush; 10.4 / 31 vs 10.7 / 32 ms at a 10 ms flush | 2026-12-05, test QuestDB 10.1.0 |
| Shared writer, 10 min each, live stack | orderbooks commits/s 62.4 -> 18.4 (2.8 -> 9.3 rows/commit); QuestDB 4.64 -> 3.50 cores; receipt -> pushed p50/p90/p99 44/60/92 -> 34/55/80 ms; loop lag p99 unchanged (max 3-8 ms, writer 8 ms) | 2026-12 (173 orderbooks rows/s, 57 bbo rows/s, per-process senders vs one shared writer). A 5 min repeat of the old mode under host load 22: 4.22 cores, 47/67/106 ms |
| Client flush 25 ms vs 50 ms under host load | p50 to the host subscriber 112 -> 184 ms on trades at 25 ms, QuestDB +0.6 cores: 25 is worse, so 50 | 2026-12-05 |
| Hold-back design (one sender holds rows X ms and commits them time-ordered) | write amp 1.0, ~0.4 cores and ~2.5x fewer bytes written on `trades`, but ~X + 40 ms latency (X = 50: receipt -> visible p50 44 -> 90 ms): not done | 2026-12-05, 8 min of live trades replayed on a throwaway QuestDB |

## Shared writer A/B on a throwaway QuestDB (2026-12)

Setup: QuestDB 10.2.0 `--cpus=2`, 4 synthetic producers on the real handlers (~130 trades/s bursty, ~100
orderbooks rows/s, ~85 bbo rows/s), 120 s per run, `nice`, host load 7-10. The 2-core cap saturates at 20 ms and
10 ms flush, so those latencies are CPU-bound and above the live stack's. OLD = per-process senders, 50 ms
interval flush, trades client stamps, books server stamps. NEW = one stamping writer, adaptive flush.

| Metric | OLD | NEW (50 ms) | NEW 20 ms | NEW 10 ms |
|---|---|---|---|---|
| Rows committed with `timestamp` below the max already seen (trades / orderbooks / bbo) | 43.3% / 5.6% / 4.6% (repeat 43.7 / 6.0 / 4.4) | 0 / 0 / 0 | 0 / 0 / 0 | 0 / 0 / 0 |
| `table_write_amp` p50 / p90 / p99, trades | 36 / 3,248 / 12,160 (repeat 4.4 / 3,376 / 12,416) | 1.0 / 1.0 / 1.0 | 1.0 | 1.0 |
| `table_write_amp`, orderbooks and bbo | 1.0 | 1.0 | 1.0 | 1.0 |
| WAL commits/s trades / orderbooks / bbo | 55 / 71 / 62 | 19.9 each (the three commit together) | 44-45 / 48 / 45 | 68 / 82 / 66 |
| QuestDB CPU (docker stats avg) | 2.11 cores (at the cap) | 1.32 | 2.14 | 2.08 (at the cap) |
| receipt -> pushed p50 / p90 / p99, trades (ms) | 68.5 / 116 / 146 | 31 / 51 / 58 | 22-24 / 58-64 / 81-86 | 42 / 82 / 99 |
| receipt -> pushed, orderbooks (ms) | 83 / 131 / 166 | 45 / 76 / 99 | 40 / 78 / 112 | 54 / 96 / 127 |

At the 2-core cap an interval shorter than 50 ms only adds commits and CPU; the Rust ingest runs at `INGEST_FLUSH` 10 ms on the 12-core host (first table).

As-of join check (same setup, 40 s, 3 symbols per producer, bursty, conflation on): the receipt join
(`aj(trades, books, on=["exchange", "symbol", "receipt_timestamp"])`) has 0 look-ahead rows and equals a Python
reference for every one of 5,046 trades; the designated-timestamp `ASOF JOIN` returned an OLDER book than the
receipt join for 20.2% of trades (book-receipt difference p50 0 / p90 34 / p99 75.5 / max 99 ms: conflation
interval + socket hop + flush), with 0 look-ahead rows seen.

## QuestDB 10.3.0: merge-append and partition size (2026-12-14)

Disposable e2e stack (`docker/e2e`, ports 39xxx), QuestDB 10.3.0 `--cpus=2` / 4 GB, the Python ingest at 1.5 cpus with live feeds
(all 8 venues, orderbooks on, one writer, 50 ms flush), fresh data directory per run, 3 min warm-up then a 10 min
window (cgroup `cpu.stat` / `io.stat` deltas, `wal_tables()` writer txns, three `SUBSCRIBE` clients for 120 s:
receipt -> pushed). Then `strace -f -c` on the QuestDB JVM for 60 s (per WAL commit of all tables and views) and
`filefrag` of the newest partition's `.d` / `.i` files. `tables()` write amp is cumulative since start. Host load 6-10.
Runs: A = all HOUR, B = orderbooks/bbo 15 MINUTES + trades/perps_liquidity 30 MINUTES, C = orderbooks/bbo 5 MINUTES +
trades/perps_liquidity 30 MINUTES; `_off` / `_on` = `QDB_CAIRO_O3_PARTITION_MERGE_APPEND_ENABLED`.

| run | QuestDB cores (throttled s/s) | write MB/s | write IOs/s | WAL commits/s (all) | fallocate/commit (60 s strace) | pwrite64/commit | ftruncate/commit |
|---|---|---|---|---|---|---|---|
| A_off | 1.94 (1.88) | 0.60 | 51 | 150.7 | 4.85 | 11.27 | 2.42 |
| A_on | 1.50 (0.20) | 0.70 | 102 | 153.2 | 0.37 | 9.73 | 0.00 |
| B_off | 1.93 (1.79) | 0.61 | 50 | 153.4 | 4.21 | 10.44 | 2.10 |
| B_on | 1.60 (0.28) | 0.72 | 102 | 162.3 | 0.38 | 9.28 | 0.00 |
| C_off | 1.94 (1.81) | 0.62 | 50 | 157.7 | 4.47 | 10.73 | 2.23 |
| C_on | 1.55 (0.19) | 0.71 | 104 | 160.2 | 0.37 | 9.68 | 0.00 |

- Write amplification is 1.0 everywhere: the writer commits in timestamp order, so partition size and
  merge-append do not change it.
- Merge-append on, in all three layouts: ~20% less CPU (1.50-1.60 vs 1.93-1.94 cores; off is throttled at the
  2-core cap 1.8 s per s, on 0.2-0.3), 2-8 ms lower p50 and lower p99; but 2x the write IOs (102 vs 50 per s,
  +17% bytes), and column files in 4 KB pieces (newest orderbooks HOUR partition 22,501 extents for 96 MB vs 202
  for 107 MB; trades 3,669-8,012 vs 54). fallocate per commit went DOWN (0.37 vs 4.2-4.9; ftruncate 0 vs 2.1-2.4):
  this load does not reproduce the ~45x fallocate of questdb/questdb#8849, but does reproduce its fragmentation
  and write-IO increase. Decision: off (the 10.2.0 behaviour) while #8849 is open; it is a QuestDB restart to flip.
- Partition size: no measurable difference in write amp, CPU, commits or latency between HOUR, 30, 15 and 5
  MINUTES. Partitions held at full TTL: orderbooks (TTL 1 HOUR) HOUR 1-2 (up to 2 h of books kept), 15 MINUTES
  4-5, 5 MINUTES 12-13 (~1 h 05 kept, newest partition 16.8 MB instead of 107 MB); bbo (1 DAY) 25 / 97 / 289;
  trades and perps_liquidity (3 DAYS) 73 at HOUR, 145 at 30 MINUTES (perps_liquidity has 44 column files per
  partition: 3,212 vs 6,380 files). Chosen: orderbooks 5 MINUTES (half the retained books, TTL drops 5 min at a
  time), every other table HOUR (no gain, more files).
- TTL on 5 MINUTES partitions (`storage_policy.sh`): TTL 1 HOUR over 3 h of rows keeps 13 partitions, oldest row
  exactly max - 1 h; storage-policy units stay HOUR and up (`15 minutes` is rejected) and a 5 MINUTES table converts
  to Parquet with identical data.

## Write amplification: why one writer, HOUR partitions and period views

Source: the `tables()` columns `table_write_amp_*` (they do not depend on telemetry). Today every table is at 1.0.

| Table | Setup at the time | Write amp p50 / p90 / p99 | Led to | Date |
|---|---|---|---|---|
| `trades` | DAY partitions, client stamps, DEDUP | ~20,000x | HOUR partitions | undated |
| `trades` | HOUR, several writers each with its own clock | ~1 / 9,000-14,000 / 65,000-225,000; DEDUP was not the cause | one shared writer that stamps in commit order | 2026-12-05 |
| `orderbooks` | four writers, client stamps | 3,184 / 24,320 / ~52,000 at 63 txn/s | the same | 2026-12-05 |
| `perps_liquidity` | venue time as designated timestamp | p99 ~31,000; as-of joins looked ahead by the exchange -> receipt delay (14 ms Coinbase to 219 ms Deribit / 401 ms Hyperliquid p50) | writer stamp, venue time in `exchange_timestamp` | 2026-12 |
| `orderbooks_1s`, 10 s views | plain `REFRESH IMMEDIATE` (rewrote the open bucket on every base commit) | p50 1,200-2,600 / ~300 | `REFRESH IMMEDIATE PERIOD` (closed buckets only) | undated |
| All three views refreshed by the ingest | `REFRESH IMMEDIATE` (period views: two empty commits per base commit) | 227 WAL commits/s in total | `REFRESH MANUAL`, triggered per interval: 93/s, same contents, same age | 2026-12-19, e2e, 8 exchanges |

## QuestDB CPU and disk

| What | Result | Date |
|---|---|---|
| Defaults (12-thread pools, 25 ms flush, ~140 tiny commits/s, ~900 INFO lines/s) | ~6.6 of 12 cores for ~300 rows/s, load average 24-28 | undated |
| After pools 2/4/4, WAL apply 2, MV refresh 1, logging off, 250 ms flush | ~2.2 cores; all tables HOUR-partitioned ~1.8 cores | undated |
| 10.2.0 under the 2026-12 load (Python ingest, 50 ms flush, orderbooks on) | 4.4-5.8 cores, mostly per-commit overhead (~62 WAL commits/s before the shared writer), not O3 merges; ~2.1 cores with `INGEST_ORDERBOOKS=0` | undated |
| Local `sys.telemetry_wal` with `QDB_TELEMETRY_ENABLED=false` alone | ~1.2M rows / 70 MB per 30 min: `QDB_TELEMETRY_DISABLE_COMPLETELY=true` removes it | undated |
| `QDB_CAIRO_WRITER_DATA_APPEND_PAGE_SIZE` 16M -> 1M | 3.3 GB -> 0.8 GB data dir, nothing else changed (the 16M default preallocated ~700 MB for a few thousand rows of a 42-column table) | undated |
| Deephaven `UpdateGraph` logging | ~500 INFO lines/min until `-DUpdateGraph.minimumCycleDurationToLogMillis=1000` | undated |

## Ingest, hard kills and replay

- Throwaway QuestDB, one writer: 0 duplicates and 0 lost acknowledged rows over 10 writer SIGKILLs (spool
  and no spool), 3 QuestDB restarts, 3 QuestDB SIGKILLs (2026-12). Commit 7878a58 (before ack-after-durable
  and the resend guards) stored 20 orderbooks and 10 bbo duplicates over 10 writer SIGKILLs.
- 5 container SIGKILLs lost 6 trades, 23 book, 5 bbo and 1 liquidity rows, all unacknowledged (about one flush
  window); the per-process design lost its unflushed buffer the same way (2026-12).
- Spool replay after a writer restart repeats ~6 rows per SIGKILL (frames committed but not yet recorded as
  acked); DEDUP collapses them (2026-12).

## Reads

| What | Result | Date |
|---|---|---|
| `SNAPSHOT 15m` of ~280k trade rows: another subscriber's max gap | 1.0-1.4 s with the old multi-scan snapshot; 0.24-0.46 s (~235k rows) with one pinned scan | 2026-12-05 |
| Deephaven plugin exactness (`verify.py`) | 100k rows at 5k rows/s exact; QuestDB restart mid-stream: 4 resubscribes, 1,501 re-sent rows dropped, 0 lost | 2026-10 |
| Cold storage | `e2e.py` ALL PASSED 302 s; `stress.py` 2,284 inserts, 761 late into old partitions, 27,364 rows exact on both nodes | 2026-12-05 |
| Storage-policy checks | 31/31 on the 10.2.0 test image | 2026-12-05 |
| Backup / restore | `make backup` ~1 min for 2 GB, ~9 GB of partition versions added by live writes meanwhile; a ~10 min checkpoint hold grew the data dir 2 GB -> 42 GB; `make restore-drill` ~30 s for 2.2 GB | undated |
| whole-orderbooks table lost to the 1 hour TTL | 385,052 published rows lost within the hour by an unbounded backend: why `orderbooks_live.py` bounds `history_seconds` | undated |
| deephaven.ui coin switch + preset click | 4 `KeyError: 'Key 0 not initialized'` tracebacks (cosmetic, upstream), 0 per minute idle | undated |
| Crossarb board, quote receipt -> KPI tile in the browser (`docker/e2e/crossarb_tile_latency.py`) | p50 / p90 1.06 / 1.74 s with `ui.use_table_data` on four tables and a 2 Hz WebGL history chart; 0.34 / 0.50 s with one table listener per underlying, a 1 Hz chart and `render_mode="svg"` (browser long tasks p90 250-320 -> 86 ms) | 2026-12-14, e2e, Deephaven capped at 2 CPUs |

## Java TDS (`qdb_live.tds_table`)

2026-12-13, disposable e2e stack (QuestDB 2 cpus / 4 GB, Deephaven 2 cpus / -Xmx4g,
the Python ingest at 1.5 cpus, all 8 venues, orderbooks on, one writer, 50 ms flush), harness `docker/e2e/smooth_probe.py`
(Python listeners on `receipt_timestamp`, `TdsHops`, push ring tables of the same tables side by side).
Host load 9-16 during the runs.

| What | Result |
|---|---|
| late rows, same stream, 345 s: clock watermark W = now (before) vs stream watermark (now) | trades 1,785 vs 0, orderbooks 356 vs 0, bbo (4 symbols) 331 vs 0; the clock variant's safety net raised the settle 3-8 times to 100-160 ms (on the earlier e2e run: 512 ms orderbooks, 155 ms bbo); the stream variant stays at settle 0, 0 raises, unattributed / missing / extra 0 |
| receipt -> Python listener p50 / p90 / p99 / max (before: e2e 2026-12-13 morning, settle raised) | trades 303 / - / 364 -> 46 / 79 / 109 / 317 ms; orderbooks 515 / - / 564 -> 42 / 77 / 110 / 328 ms; bbo 158 / - / 234 -> 43 / 79 / 111 / 325 ms |
| same, push ring table of the same table (reference) | trades 48 / 80 / 111, orderbooks 43 / 78 / 112, bbo 44 / 80 / 115 ms |
| TdsHops trades / orderbooks / bbo p50 (p99) | arrive (row stamp -> plugin) 43 (103) / 38 (100) / 39 (94) ms, plugin (index + handleUpdate + requestRefresh) 0.11 (1.1) / 0.04 (0.35) / 0.03 (0.3) ms, cycle (-> listener) 1.3 (12) / 0.9 (7.6) / 1.0 (9.1) ms: the time is the writer flush + QuestDB + push, the TDS adds ~1-2 ms |
| inter-update gaps of the listener (mean / std / p99 / max) | trades 57 / 30 / 147 / 315 ms, orderbooks 51 / 25 / 101 / 317, bbo 114 / 75 / 349 / 489: identical to the push tables (57 / 30 / 146 / 310, 51 / 25 / 102 / 308, 115 / 75 / 350 / 490); 0 gaps > 500 ms |
| startup `tds_table` (history counted with HISTOGRAM, key store loaded) | trades 600 s = 131,436 rows: 1.0 s (130k keys); orderbooks 900 s = 149,274 rows: 0.20 s; bbo 600 s filtered = 15,880 rows: 0.11 s |
| first full read of the history (cold pages from QuestDB) | trades `agg_by(count, sum(size))` 131k rows 0.51 s; orderbooks `bids[0][0]` of every row 149k rows 1.4 s; bbo 16k rows 0.10 s |
| full read while live rows arrive (mostly hot) | trades 171k rows 0.13 s; orderbooks 181k rows (`double[][]`) 0.85 s |
| a 100 s `docker pause` of the whole stack | 0 late rows after it; orderbooks / bbo resubscribed once (stall watchdog, SINCE resume), trades caught up on its stream |
| 15 min soak (22:15-22:30 local; the host watchdog paused the stack twice for 80-90 s inside it) | late_rows 0, settle 0, 0 raises, unattributed / missing / extra / read_wait_timeouts 0 on all three; JVM threads 62 flat, QuestDB connections 8 flat, heap after `GC.run` 774 MB with 382k trades + 344k orderbooks + 44k bbo TDS rows (grows with the tables, hot budget 200k rows each); 0 ERROR lines; every WARN is a stall-watchdog reconnect or a `subscription ended` of the pauses; p50 latency and gaps as above, tails dominated by the pauses (push tables identical) |
| exactness, closed 15 min window after the soak | trades 189,756 rows, notional / price sums equal to QuestDB (1e-6 relative), 189,756 distinct trade ids, 0 duplicate keys; orderbooks 141,953 rows, sums of `bids[0][0]` / `asks[0][0]` equal; bbo (4 symbols) 20,688 rows, bid / ask sums equal |

## Java TDS: cold pages by column (2026-12-27)

`tds_table(..., column_fetch=True)` (prototype) against the default, `docker/deephaven/plugin/test/tds/column_fetch.py
bench`: synthetic tables with the real columns, QuestDB 10.3.0 (released build) and Deephaven 43.1 at 2 CPUs each on
one 4-core machine, warm OS page cache, a new TDS table per run, median of 5 runs in ms.

| Table | Read | Default | column_fetch | Queries |
|---|---|---|---|---|
| `trades`, 1M rows, 14 columns | `sum(size)` | 352 | 61 | 16 / 16 |
| | `sum(price * size)` by symbol | 457 | 214 | 16 / 18 |
| | every column (`select()`) | 1,545 | 712 | 80 / 89 |
| `perps_liquidity`, 250k rows, 44 columns | `avg(mid)` | 144 | 15 | 4 / 4 |
| | every column (`select()`) | 186 | 410 | 4 / 93 |
| `orderbooks`, 250k rows, 20 levels | count by exchange | 233 | 26 | 4 / 4 |
| | `bids[0][0]` | 344 | 209 | 4 / 4 |
| | `bids[0][0] + asks[0][0]` | 349 | 334 | 4 / 5 |

`select()` reads column by column: on `trades` (16 pages) the default's 8-page cache is evicted between columns and
whole rows are fetched again (70M cells for 14M); on `perps_liquidity` (4 pages) it all fits, and one query per
column costs more than one wide query.

Measurements of the retired Python TableDataService: `git show fbe544c:CLAUDE.md` ([history](history/README.md)).
