# Java TableDataService over QuestDB push (phase 1)

Branches `java-tds/phase1` and `java-tds/phase1-fixes` (on `java-tds/spike-ci`), merged on the local integration branch `integration/all`; `cleanup/java-tds-default` makes it the default live table. Code: `docker/deephaven/plugin/tds/` (core: `LiveIndex`,
`HistoryIndex`, `KeyStore`, `PageReader`, `TotalOrder`, `Chunks`; integration: `QuestDbTds`, `TdsLocations`,
`ChunkBatch`, `Layout`, `Cells`, `QdbClients`, `TdsSchema`), `common/.../ProgressMarkers.java`, Python
`data/deephaven/notebooks/lib/qdb_live.py` (`tds_table`).

## Design (decided)

- Speed first. Rows from `SUBSCRIBE t SINCE w0` are folded into `LiveIndex` on the receiving thread, then
  `location.handleUpdate` + `UpdateGraph.requestRefresh()` on the same thread. The tail is served from RAM.
- One location (`TdsLocations`, mirrors `PythonTableDataService`).
- Watermark: W = min(now - settle, newest pushed timestamp + 1) (`LiveIndex.Config.streamWatermark`). The shared
  writer stamps `orderbooks`, `bbo`, `trades`, `perps_liquidity` from one clock in commit order, so the stream term
  never passes a row still in flight; W = now alone made the rows stamped since the writer's last flush late in
  every next commit (fixed 2026-12-13, see Verified).
- Settle: 0 for every table; a table stamped by another clock needs `tds_table(settle_ms=...)` of at least its
  lateness.
- Late rows (below the watermark) are appended at the end, kept in RAM, bounded by `max_late_rows`.
- History below w0 is counted once, pinned to one transaction, and paged from QuestDB with range queries.

## Start order (invariant, `QuestDbTds.start`, `HistoryIndex.Counter`)

1. `SUBSCRIBE t SINCE w0 [WHERE sym IN (...)] [PROGRESS 100]` (txn T0). Every row committed after T0 is pushed.
2. Key load (DEDUP tables): key columns of `[max(start, w0 - key_horizon), w0)` into the `KeyStore` (state S1 >= T0).
3. `HISTOGRAM t FROM start TO w0 BUCKET 1s` gives counts and the seqTxn of its MVCC reader. That is f0 >= S1
   (`HistoryIndex.fromPinnedBuckets`). Pushed rows with ts < w0 and seq <= f0 are dropped as already counted.

## What phase 1 adds

| Item | State |
|---|---|
| `KeyStore`: 64-bit key hashes per 1 h bucket, primitive open addressing, sealed to load 0.8, 6 h horizon (`key_horizon_seconds`). A late UPSERT into an evicted RANGE is decided at push time, locally. An upsert below the store's coverage fails the table with a "Resync" error. | done; 300 rows/s x 6 h = 6.48 M keys, 60 MB, 10.9 B/row |
| History pinned to the HISTOGRAM seqTxn | done (the plugin returns `seq_txn`) |
| Symbol filter (`symbols=`) on SUBSCRIBE, resume, key load and page queries | done |
| Symbol-filtered history counts | client side done: it tries `HISTOGRAM ... WHERE`. On the current plugin it falls back to an SQL count that `HistoryIndex.acceptUnpinned` accepts only when provably exact. **Plugin change needed**, see below |
| `double[][]` columns (orderbooks bids/asks): definition from `table_columns()`, total order and key hash by raw bits | done (compiled; live check pending) |
| `history_seconds` (None/-1 = whole table), `settle_ms`, `max_late_rows` | done |
| Stats: `tds_table(...).stats()` returns a dict (size, late_rows, unattributed, unresolved_keys, lag_ms, settle_ms, settle_raises, key store, progress_txn, reads, failure) | done |
| Settle safety net: more than 100 late INSERT rows in 10 s raises the settle to max(2x, 1.25 x the largest lag), capped by `settle_cap_ms` (2 s), a WARN line. Lowered back to `settle_ms` after 60 s without a late row (INFO, `settle_lowers`); a raise after a lowering doubles that wait (up to 64x). | done |
| A table that failed for good (late-row cap, key horizon, schema change, dropped or recreated table) fails the Deephaven table through its location, ends the stream (`TableFailedException` is a `FatalStreamException`: no resubscribe loop), stops the fold timer and the pool and leaves the registry, so `tds_table` again starts a new one; every option is in the registry key, `tds_close(table)` releases instances (no automatic release: no safe point). The schema read sends the bearer token and has timeouts; the start lock is per key. Check: `plugin/test/tds_lifecycle.py` (disposable stack), `ClientPool` / `OptionsKey` / `TdsSchema` unit tests | done |
| `max_late_rows` failure message names the settle, the raises, `settle_ms` / `max_late_rows` | done |
| PROGRESS marker client (TDS default on, push tables `-Dqdb.progress=true`): markers are split off before decoding, dedup and SINCE bookkeeping. The marker txn feeds `LiveIndex.noteProgress`, so `PageReader` stops waiting as soon as T >= the applied txn. An older plugin is retried without PROGRESS. | done; the plugin side is merged (`questdb-plugin/progress`); not yet run live. The older-plugin fallback is being removed: the TDS requires a plugin with PROGRESS and `HISTOGRAM ... WHERE` |

## Plugin change (done)

`HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <w> WHERE <symbol col> IN ('a', ...)` (also `= 'a'`) is implemented
in the plugin (`questdb-plugin/histogram-where`, `-fixes`; see `docker/questdb/plugin/README.md`) with the same
parser as SUBSCRIBE's WHERE, counted as of the same pinned `TableReader`. The client's unpinned SQL-count
fallback (accepted by `HistoryIndex.acceptUnpinned` only when provably exact) is being removed together with the
older-plugin fallback.

## Verified

- `tds/test.sh`: 40 pure-core tests pass (JDK 25, no Deephaven or QuestDB). The new ones cover the key store
  (basic, the 6 h sizing case), a late upsert answered by the store, the horizon failure, pinned history with
  SUBSCRIBE before HISTOGRAM, unpinned acceptance, symbol-filter keys/history/pages, the safety net, marker
  splitting on a synthetic batch with NULL data cells, and a marker ending a cold read wait.
- `ONLY=threads_stress REPEAT=50 ./run_loop.sh`: pass.
- `build.sh` against Deephaven 43.1's server jars + questdb-client 1.3.13 (image
  `deephaven-qdb:43.1-qdbclient1.3.13`): all three jars compile. `docker/deephaven/Dockerfile` pins 1.3.12 (`QDB_CLIENT_VERSION`).
- 2026-12-13, e2e stack (QuestDB 2 cpus, Deephaven 2 cpus / -Xmx4g, cryptofeed 1.5 cpus, all 8 venues, orderbooks
  on), branch `java-tds/smooth`: numbers in [../performance.md](../performance.md) "Java TDS". PROGRESS markers reach
  the TDS (`markers` > 0, `progress_txn` advances, `read_wait_timeouts` 0) after the plugin's NULL-cell fix; late_rows
  0 at settle 0 on trades / orderbooks / bbo (filtered); receipt -> listener equal to the push tables.

## Left

1. Done 2026-12-13 on the e2e stack: exactness of trades, orderbooks (`double[][]`) and a filtered `bbo` over a
   closed 15 min window, latency, late rows, PROGRESS (`read_wait_timeouts` 0 on the filtered table), a 15 min
   soak. Done 2026-12-14 (final e2e of `integration/release`): a QuestDB restart and a cryptofeed SIGKILL (spool
   replay) under live TDS tables (resubscribed by themselves, exact, 0 late / missing), and an idle filtered table
   (0 resubscribes in 75 s, PROGRESS markers keep the stall watchdog quiet).
2. Default: done (`cleanup/java-tds-default`, notebooks use `tds_table`, Python backends removed).
3. Open: rows under a TTL partition drop. The TDS is one append-only `TableLocation` (positions never move or
   shrink), so rows QuestDB's TTL drops after they were published stay in the table as null rows
   (`missing_rows`, one WARN per table); formulas over object / array columns must be null-safe
   (`orderbooks_live.py`). A clean head needs one location per QuestDB partition with
   `TableUpdateMode.ADD_REMOVE` and location removal when the partition is dropped (`LiveIndex` segments per
   location, page reads per location, the history count per partition): a redesign, not done in the release.
   Regression check of the current behaviour: `docker/deephaven/plugin/test/tds/ttl_drop.py`.
