# Measured numbers

Every number here was measured on this stack on the date given and is not a guarantee. "2026-12" means the
December 2026 trades-writer / shared-writer work (the exact day was not recorded); "undated" means the old
docs gave no date (all before 2026-12-13). Hardware: a 12-core host,
QuestDB 10.2.0 and Deephaven 43.1 unless stated. The rules the numbers led to are in
[CLAUDE.md](../CLAUDE.md) and the topic guides, which link here.

## End-to-end latency

| What | Result | Date, setup |
|---|---|---|
| Rows visible in QuestDB after the tick | ~20-150 ms (QWP); ILP/HTTP defaults ~560 ms median | undated |
| Deephaven push table, receipt -> listener | ~3 ms p50 at a 2 ms producer flush | 2026-10, test QuestDB, 300 rows/s |
| Push table seen in Deephaven p50 / p99 (flush 2 / 10 / 100 ms) | 3.2 / 50, 6.8 / 62, 59 / 133 ms | 2026-10: Deephaven 42.6, QuestDB 10.0.1, 2 vCPU, 300 rows/s, 1 % exact re-sends |
| Same, cycle-paced instead of `requestRefresh` (250 ms / 100 ms cycle, 100 ms flush) | 182 / 335 and 111 / 190 ms | same |
| Deephaven 43.1 vs 42.7 side by side (p50 / p99 seen in Deephaven) | 58 / 108 vs 59 / 109 ms at a 100 ms flush; 10.4 / 31 vs 10.7 / 32 ms at a 10 ms flush | 2026-12-05, test QuestDB 10.1.0 |
| Shared writer, 10 min each, live stack | orderbooks commits/s 62.4 -> 18.4 (2.8 -> 9.3 rows/commit); QuestDB 4.64 -> 3.50 cores; receipt -> pushed p50/p90/p99 44/60/92 -> 34/55/80 ms; worker loop lag p99 unchanged (max 3-8 ms, writer 8 ms) | 2026-12 (173 orderbooks rows/s, 57 bbo rows/s, per-process senders vs one shared writer). A 5 min repeat of the old mode under host load 22: 4.22 cores, 47/67/106 ms |
| Hard kill of the shared writer | restarted by the supervisor in ~1 s, no receipt gap above the usual 0.4 s on any exchange/symbol | 2026-12, before acks were added |
| Live baseline `SUBSCRIBE trades` (client receipt stamps) | arrival - `timestamp` p50 47.7 / p90 62.5 / p99 83.0 / max 127.9 ms (3 min, 12,334 rows) | 2026-12, before the writer stamp |
| Server-stamp change on `orderbooks` (history) | pub/sub latency 143 / 285 / 563 -> 44 / 58 / 87 ms (p50 / p90 / p99); host subscriber p50 43 ms | 2026-12-05 |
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

A trailing interval shorter than 50 ms only adds commits and CPU on this host, so `flush_ms` stays 50.

As-of join check (same setup, 40 s, 3 symbols per producer, bursty, conflation on): the receipt join
(`aj(trades, books, on=["exchange", "symbol", "receipt_timestamp"])`) has 0 look-ahead rows and equals a Python
reference for every one of 5,046 trades; the designated-timestamp `ASOF JOIN` returned an OLDER book than the
receipt join for 20.2% of trades (book-receipt difference p50 0 / p90 34 / p99 75.5 / max 99 ms: conflation
interval + socket hop + flush), with 0 look-ahead rows seen.

## QuestDB 10.3.0: merge-append and partition size A/B (2026-12-14)

Disposable e2e stack (`docker/e2e`, ports 39xxx), QuestDB 10.3.0 `--cpus=2` / 4 GB, cryptofeed 1.5 cpus with live feeds
(all 8 venues, orderbooks on, shared writer, 50 ms flush), fresh data directory per run, 3 min warm-up then a 10 min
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

| run | table | partitionBy | write amp p50/p90/p99 (n) | commits/s | rows/commit p50 | active partition: files / extents / MB |
|---|---|---|---|---|---|---|
| A_off | trades | HOUR | 1.0 / 1.0 / 1.0 (12208) | 15.7 | 3 | 2026-12-14T07.1: 15 / 54 / 28.3 |
| A_off | orderbooks | HOUR | 1.0 / 1.0 / 1.0 (15398) | 19.9 | 8 | 2026-12-14T07.3: 8 / 202 / 107.0 |
| A_off | bbo | HOUR | 1.0 / 1.0 / 1.0 (6830) | 8.7 | 2 | 2026-12-14T07.0: 9 / 18 / 9.4 |
| A_off | perps_liquidity | HOUR | 1.0 / 1.0 / 1.0 (8813) | 11.5 | 1 | 2026-12-14T07.1: 44 / 88 / 46.1 |
| A_on | trades | HOUR | 1.0 / 1.0 / 1.0 (12575) | 16.3 | 3 | 2026-12-14T08.538: 15 / 3669 / 15.6 |
| A_on | orderbooks | HOUR | 1.0 / 1.0 / 1.0 (15488) | 20.0 | 8 | 2026-12-14T08.747: 8 / 22501 / 96.2 |
| A_on | bbo | HOUR | 1.0 / 1.0 / 1.0 (7037) | 9.0 | 2 | 2026-12-14T08.331: 9 / 352 / 1.4 |
| A_on | perps_liquidity | HOUR | 1.0 / 1.0 / 1.0 (8874) | 11.5 | 1 | 2026-12-14T08.378: 44 / 1190 / 4.9 |
| B_off | trades | 30 MINUTES | 1.0 / 1.0 / 1.0 (12360) | 16.4 | 3 | 2026-12-14T0800.1: 15 / 54 / 28.3 |
| B_off | orderbooks | 15 MINUTES | 1.0 / 1.0 / 1.0 (15431) | 20.0 | 8 | 2026-12-14T0815.1540: 8 / 176 / 92.3 |
| B_off | bbo | 15 MINUTES | 1.0 / 1.0 / 1.0 (6972) | 9.1 | 2 | 2026-12-14T0815.669: 9 / 18 / 9.4 |
| B_off | perps_liquidity | 30 MINUTES | 1.0 / 1.0 / 1.0 (8867) | 11.5 | 1 | 2026-12-14T0800.1: 44 / 88 / 46.1 |
| B_on | trades | 30 MINUTES | 1.0 / 1.0 / 1.0 (14714) | 19.2 | 6 | 2026-12-14T0830.2075: 15 / 8012 / 34.2 |
| B_on | orderbooks | 15 MINUTES | 1.0 / 1.0 / 1.0 (15457) | 20.0 | 9 | 2026-12-14T0830.2302: 8 / 20733 / 88.6 |
| B_on | bbo | 15 MINUTES | 1.0 / 1.0 / 1.0 (7763) | 10.2 | 3 | 2026-12-14T0830.1050: 9 / 438 / 1.8 |
| B_on | perps_liquidity | 30 MINUTES | 1.0 / 1.0 / 1.0 (8714) | 11.3 | 1 | 2026-12-14T0830.1279: 44 / 1104 / 4.5 |
| C_off | trades | 30 MINUTES | 1.0 / 1.0 / 1.0 (13739) | 17.8 | 3 | 2026-12-14T0830.1: 15 / 53 / 28.3 |
| C_off | orderbooks | 5 MINUTES | 1.0 / 1.0 / 1.0 (15326) | 19.9 | 8 | 2026-12-14T0855.14971: 8 / 32 / 16.8 |
| C_off | bbo | 5 MINUTES | 1.0 / 1.0 / 1.0 (7193) | 9.1 | 2 | 2026-12-14T0855.7016: 9 / 18 / 9.4 |
| C_off | perps_liquidity | 30 MINUTES | 1.0 / 1.0 / 1.0 (8927) | 11.8 | 1 | 2026-12-14T0830.1: 44 / 88 / 46.1 |
| C_on | trades | 30 MINUTES | 1.0 / 1.0 / 1.0 (13966) | 18.5 | 4 | 2026-12-14T0900.3154: 15 / 5124 / 21.7 |
| C_on | orderbooks | 5 MINUTES | 1.0 / 1.0 / 1.0 (15468) | 19.9 | 8 | 2026-12-14T0910.15806: 8 / 1087 / 5.2 |
| C_on | bbo | 5 MINUTES | 1.0 / 1.0 / 1.0 (7449) | 9.7 | 3 | 2026-12-14T0910.7612: 9 / 25 / 0.1 |
| C_on | perps_liquidity | 30 MINUTES | 1.0 / 1.0 / 1.0 (8819) | 11.4 | 1 | 2026-12-14T0900.2174: 44 / 975 / 4.0 |

| run | trades p50/p99 ms | orderbooks p50/p99 | bbo p50/p99 |
|---|---|---|---|
| A_off | 38.1 / 186.8 (receipt) | 39.3 / 114.1 (receipt) | 39.5 / 123.3 (receipt) |
| A_on | 35.8 / 89.9 (receipt) | 33.3 / 97.1 (receipt) | 35.2 / 117.2 (receipt) |
| B_off | 43.6 / 104.2 (receipt) | 38.6 / 116.4 (receipt) | 40.0 / 140.7 (receipt) |
| B_on | 34.8 / 87.9 (receipt) | 33.9 / 106.0 (receipt) | 33.2 / 133.9 (receipt) |
| C_off | 40.2 / 112.1 (receipt) | 36.2 / 119.0 (receipt) | 39.5 / 122.5 (receipt) |
| C_on | 36.0 / 99.8 (receipt) | 34.3 / 97.8 (receipt) | 34.1 / 115.3 (receipt) |

- Write amplification is 1.0 everywhere: the shared writer commits in timestamp order, so partition size and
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

## Write amplification history

Source: the `tables()` columns `table_write_amp_*`, `wal_tx_size_*` and merge rate (they do not depend on telemetry).

| Table | Setup | Write amp p50 / p90 / p99 | Date |
|---|---|---|---|
| `trades` | DAY partitions, client stamps, DEDUP | ~20,000x (the reason for HOUR partitions) | undated |
| `trades` | HOUR, client stamps + DEDUP, several writers, live | ~1 / 9,000-14,000 / 65,000-225,000 | 2026-12-05 |
| `trades` | replay of live trades on a throwaway QuestDB | DEDUP is not the cause (same without it); a 100 ms flush is worse; one shared sender alone lowers p90 ~3x (-0.2 cores) | 2026-12-05 |
| `orderbooks` | four writers, client stamps | 3,184 / 24,320 / ~52,000 at 63 txn/s, 3 rows/txn; with client stamps again within minutes: p50 552 / p90 20,223 | 2026-12-05 |
| `orderbooks` | server stamps (history; 16.5k commits after a QuestDB restart reset the histogram) | 1.0 / 1.0 / 1.0, `bbo` 1.0; QuestDB CPU only -10-12% (client 567-576% vs server 507-512% core-percent in an A/B), the rest is per-commit overhead of ~62 txn/s | 2026-12-05 |
| `orderbooks_1s`, 10 s views | plain `REFRESH IMMEDIATE` (rewrote the open bucket on every base commit) | p50 1,200-2,600 on `orderbooks_1s`, ~300 on the 10 s views: fixed by period refresh | undated |
| `perps_liquidity` | exchange stamps | p99 ~31,000 (31,488): fixed by the writer stamp | undated |

Receipt -> as-of lookahead of the old `perps_liquidity` stamp (venue book time vs trades): 14 ms Coinbase to
219 ms Deribit / 401 ms Hyperliquid p50 (2026-12).

## QuestDB CPU and disk

| What | Result | Date |
|---|---|---|
| Defaults (12-thread pools, 25 ms flush, ~140 tiny commits/s, ~900 INFO lines/s) | ~6.6 of 12 cores for ~300 rows/s, load average 24-28 | undated |
| After pools 2/4/4, WAL apply 2, MV refresh 1, logging off, 250 ms flush | ~2.2 cores; all tables HOUR-partitioned ~1.8 cores | undated |
| 10.2.0 under today's load (50 ms flush, orderbooks on) | 4.4-5.8 cores, mostly per-commit overhead (~62 WAL commits/s before the shared writer), not O3 merges; ~2.1 cores with `INGEST_ORDERBOOKS=0` | undated |
| Local `sys.telemetry_wal` with `QDB_TELEMETRY_ENABLED=false` alone | ~1.2M rows / 70 MB per 30 min: `QDB_TELEMETRY_DISABLE_COMPLETELY=true` removes it | undated |
| `QDB_CAIRO_WRITER_DATA_APPEND_PAGE_SIZE` 16M -> 1M | 3.3 GB -> 0.8 GB data dir, nothing else changed (the 16M default preallocated ~700 MB for a few thousand rows of a 42-column table) | undated |
| Deephaven `UpdateGraph` logging | ~500 INFO lines/min until `-DUpdateGraph.minimumCycleDurationToLogMillis=1000` | undated |

## Ingest, hard kills and replay

- Throwaway QuestDB, shared writer: 0 duplicates and 0 lost acknowledged rows over 10 writer SIGKILLs (spool
  and no spool), 3 QuestDB restarts, 3 QuestDB SIGKILLs (2026-12). Commit 7878a58 (before ack-after-durable
  and the resend guards) stored 20 orderbooks and 10 bbo duplicates over 10 writer SIGKILLs.
- 5 container SIGKILLs lost 6 trades, 23 book, 5 bbo and 1 liquidity rows, all unacknowledged (about one flush
  window); the per-process design lost its unflushed buffer the same way (2026-12).
- Spool replay after a writer restart repeats ~6 rows per SIGKILL (frames committed but not yet recorded as
  acked); DEDUP collapses them (2026-12).
- Writer start-up (`prepare`): ~0.25 s.
- Send path: `send_book` p50 ~11 us; frame -> writer 1.1 ms.
- One core, synthetic messages (our code only): trades ~175k msg/s, quotes ~250k msg/s, books ~70k updates/s
  conflated to one row per symbol per 250 ms; trade path 2.2 us vs 3.8 us before (1.8x) (see INGEST.md "Sizing").
- Synthetic feeds into a real QuestDB, 3 workers, 320 symbols, ~2.6k msg/s, 20 s: 32,320 trades sent = stored,
  8,320 quote changes = 8,320, 618 books = 618 (2026-10-17).

## Reads

| What | Result | Date |
|---|---|---|
| 5,000 trade rows over QWP vs the Postgres wire (the wire is retired) | 34 ms vs 74 ms | undated |
| `SNAPSHOT 15m` of ~280k trade rows: another subscriber's max gap | 1.0-1.4 s with the old multi-scan snapshot; 0.24-0.46 s (~235k rows) with one pinned scan | 2026-12-05 |
| Deephaven plugin exactness (`verify.py`) | 100k rows at 5k rows/s exact; QuestDB restart mid-stream: 4 resubscribes, 1,501 re-sent rows dropped, 0 lost | 2026-10 |
| Cold storage | `e2e.py` ALL PASSED 302 s; `stress.py` 2,284 inserts, 761 late into old partitions, 27,364 rows exact on both nodes | 2026-12-05 |
| Storage-policy checks | 31/31 on the 10.2.0 test image | 2026-12-05 |
| Backup / restore | `make backup` ~1 min for 2 GB, ~9 GB of partition versions added by live writes meanwhile; a ~10 min checkpoint hold grew the data dir 2 GB -> 42 GB; `make restore-drill` ~30 s for 2.2 GB | undated |
| whole-orderbooks table lost to the hourly TTL | 385,052 published rows lost within the hour by an unbounded backend: why `orderbooks_live.py` bounds `history_seconds` | undated |
| deephaven.ui coin switch + preset click | 4 `KeyError: 'Key 0 not initialized'` tracebacks (cosmetic, upstream), 0 per minute idle | undated |

## Java TDS (`qdb_live.tds_table`)

2026-12-13, disposable e2e stack (branch `java-tds/smooth`; QuestDB 2 cpus / 4 GB, Deephaven 2 cpus / -Xmx4g,
cryptofeed 1.5 cpus, all 8 venues, orderbooks on, shared writer, 50 ms flush), harness `docker/e2e/smooth_probe.py`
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

The retired Python TableDataService measurements are in `git show fbe544c:CLAUDE.md` ([history](history/README.md)).
