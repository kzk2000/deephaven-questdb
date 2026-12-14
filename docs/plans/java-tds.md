# Java TableDataService over QuestDB push (phase 1)

Branch `java-tds/phase1` (on `java-tds/spike-ci`). Code: `docker/deephaven/plugin/tds/` (core: `LiveIndex`,
`HistoryIndex`, `KeyStore`, `PageReader`, `TotalOrder`, `Chunks`; integration: `QuestDbTds`, `TdsLocations`,
`ChunkBatch`, `Layout`, `Cells`, `QdbClients`, `TdsSchema`), `common/.../ProgressMarkers.java`, Python
`data/deephaven/notebooks/lib/qdb_java.py` (`tds_table`).

## Design (decided)

- Speed first. Rows from `SUBSCRIBE t SINCE w0` are folded into `LiveIndex` on the receiving thread, then
  `location.handleUpdate` + `UpdateGraph.requestRefresh()` on the same thread. The tail is served from RAM.
- One location (`TdsLocations`, mirrors `PythonTableDataService`).
- Settle: 0 for writer-stamped tables (`orderbooks`, `bbo`; `trades` and `perps_liquidity` once
  `ingest/trades-writer` is deployed), at least the lateness (300 ms) for client-stamped ones. Python
  `tds_table(settle_ms=None)` picks by `WRITER_STAMPED`.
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
| Settle safety net: more than 100 late INSERT rows in 10 s raises the settle to max(2x, 1.25 x the largest lag), capped by `settle_cap_ms` (2 s). It is logged and never lowered. | done |
| `max_late_rows` failure message names the settle, the raises, `settle_ms` / `max_late_rows` | done |
| PROGRESS marker client (TDS default on, push tables `-Dqdb.progress=true`): markers are split off before decoding, dedup and SINCE bookkeeping. The marker txn feeds `LiveIndex.noteProgress`, so `PageReader` stops waiting as soon as T >= the applied txn. An older plugin is retried without PROGRESS. | done (against plugin branch `questdb-plugin/progress`, not run live) |

## Plugin change needed (`docker/questdb/plugin`, not done here)

`HISTOGRAM <table> FROM <lo> TO <hi> BUCKET <w> WHERE <symbol col> IN ('a', ...)` (also `= 'a'`), with the
same parser as SUBSCRIBE's WHERE. It counts only rows whose symbol key is in the set, as of the same pinned
`TableReader`. Binary search is no longer enough: scan the symbol column (int keys) between the boundary
indexes of each bucket, after resolving the values to keys once per reader. It returns the same columns
(`bucket, n, seq_txn` + total row). Without it, a filtered table falls back to the unpinned count. That count
is exact but can fail to start on a busy table whose filtered rows keep landing below w0.

## Verified

- `tds/test.sh`: 40 pure-core tests pass (JDK 25, no Deephaven or QuestDB). The new ones cover the key store
  (basic, the 6 h sizing case), a late upsert answered by the store, the horizon failure, pinned history with
  SUBSCRIBE before HISTOGRAM, unpinned acceptance, symbol-filter keys/history/pages, the safety net, marker
  splitting on a synthetic batch with NULL data cells, and a marker ending a cold read wait.
- `ONLY=threads_stress REPEAT=50 ./run_loop.sh`: pass.
- `build.sh` against Deephaven 43.1's server jars + questdb-client 1.3.13 (image
  `deephaven-qdb:43.1-qdbclient1.3.13`): all three jars compile.

## Left

1. Live exactness and latency on a disposable stack (`test/tds/`: `feed.py`, `check.py`, `check_books.py`,
   `browser_hop.js`). Cover trades (client and writer stamps), orderbooks (`double[][]`), a filtered `bbo`,
   a QuestDB restart and a late-upsert replay.
2. The PROGRESS marker against the real plugin: merge `questdb-plugin/progress`, check `read_wait_timeouts`
   stays 0 on a filtered table, and check that the stall watchdog stays quiet on an idle one.
3. The `HISTOGRAM ... WHERE` plugin change (above), then drop the unpinned fallback.
4. Replace the Python backends (`qdb_backend.create_live_table`, `qdb_hybrid`) in the notebooks once 1 is
   done. Deploy order: `ingest/trades-writer` first, then the TDS on `trades`. `perps_liquidity` comes only
   after H3 (its lateness).
