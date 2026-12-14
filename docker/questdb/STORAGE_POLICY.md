# Storage policies: old partitions move to Parquet by themselves

The QuestDB in this image is built from source with `questdb-patches/0001-storage-policies.patch`
(currently rebased onto QuestDB 10.3.0). This repository implements storage-policy syntax
in its custom build; this is not the upstream Enterprise implementation. Set
a policy once, and a background job keeps converting partitions to Parquet as they age. Queries,
late (O3) rows, DEDUP and the pub/sub plugin keep working on converted partitions. With cold
storage turned on, the same policy also moves partitions to an object store and drops them there
(`TO REMOTE`, `DROP REMOTE`); see [COLD_STORAGE.md](COLD_STORAGE.md).

## Status: off by default

No table in the base stack has a storage policy (`SHOW CREATE TABLE trades` has no
`STORAGE POLICY` clause; `SELECT * FROM storage_policies()` is empty), and the cold tier
is off (`QDB_TIER_ENABLED` is unset in `docker-compose.yml`; `SELECT tier_status()` fails with
"cold storage is not enabled on this node"). The syntax is compiled in; the job runs but has
nothing to do until a policy is set.

- **Local Parquet:** run `ALTER TABLE trades SET STORAGE POLICY(TO PARQUET 1 DAY);` (admin
  when `qdb.acl` is on). It converts everything already older than a day right away.
  Materialized views and views cannot have a policy; the hourly `trades` partitions are small, so
  choose the threshold with `table_partitions('trades')` in view.
- **Cold tier (`TO REMOTE` / `DROP REMOTE`):** `make cold-up` (`docker-compose.cold.yml`
  sets `QDB_TIER_ENABLED=true`, a local S3 stand-in and the rclone mount; real buckets use
  `QDB_TIER_S3_*`), then add the remote stages. See [COLD_STORAGE.md](COLD_STORAGE.md).
- **Undo:** `ALTER TABLE trades DROP STORAGE POLICY` (converted partitions stay Parquet).

```sql
-- at creation (after PARTITION BY / TTL, before or after WAL)
CREATE TABLE trades_archive (ts TIMESTAMP, sym SYMBOL, px DOUBLE)
  TIMESTAMP(ts) PARTITION BY DAY TTL 1 YEAR STORAGE POLICY(TO PARQUET 3 DAYS) WAL;

-- on an existing table: converts everything already old enough right away, then keeps going
ALTER TABLE trades SET STORAGE POLICY(TO PARQUET 1 DAY);
-- with cold storage (QDB_TIER_ENABLED=true, COLD_STORAGE.md):
ALTER TABLE trades SET STORAGE POLICY(TO PARQUET 1 DAY, TO REMOTE 7 DAYS, DROP REMOTE 1 YEAR);
ALTER TABLE trades DISABLE STORAGE POLICY;   -- pause
ALTER TABLE trades ENABLE STORAGE POLICY;    -- resume
ALTER TABLE trades DROP STORAGE POLICY;      -- remove (converted partitions stay Parquet)

SELECT * FROM storage_policies();            -- per table: enabled, stages, pending/converted, last error
SHOW CREATE TABLE trades;                    -- includes STORAGE POLICY(...)
```

- **Threshold**: `TO PARQUET <n> HOURS|DAYS|WEEKS|MONTHS|YEARS` (or `3d`, `12h`), a multiple of the
  partition size. A partition converts once its *start* is more than the threshold before the
  table's newest row (capped at the wall clock), the same rule QuestDB uses for TTL. The active
  (newest) partition never converts.
- **Remote stages**: `TO REMOTE` and `DROP REMOTE` are accepted only when cold storage is turned
  on; otherwise they are rejected with an error. They must come in order: `TO PARQUET` ≤ `TO REMOTE` < `DROP REMOTE`.
  `DROP LOCAL` is rejected: a remote partition keeps no local data, and `TTL` covers local-only
  retention. Materialized views and views are rejected too.
- **Who may set it**: whoever may `ALTER TABLE ... CONVERT PARTITION TO PARQUET` (with `qdb.acl`: admins).

## How it runs

- One thread (`questdb-storage-policy`) checks every table with a policy every
  `storage.policy.check.interval` (default 5 min; `QDB_STORAGE_POLICY_CHECK_INTERVAL=60000` is set only
  in `docker-compose.cold.yml`, for 1 min) and right after a `SET` / `CREATE` / `ENABLE`. Failed tables are
  retried after `storage.policy.retry.interval` (10 s). `storage.policy.worker.count=0` turns it off.
- WAL tables (since 10.2.0): the job hands each aged partition to QuestDB's own partition
  compaction job (`PartitionCompactionRequestQueue.tryRequestParquetConversion`, the hook the
  Enterprise policy uses). That job encodes the logical partition off a reader snapshot (split and
  composite folders folded into one file) and has the writer swap it in only if no source folder
  changed meanwhile; otherwise the next pass asks again. WAL apply never waits for the encode.
  `storage_policies().converted_partitions` counts a WAL partition on the pass after its swap (up
  to one retry interval later). Up to 10.1.0 the patch ran its own three-step encode (prepare,
  mark ready, switch), whose `TableWriter` methods 10.2.0 removed. Non-WAL tables convert under
  the writer, as before.
- The policy is a small `_storage_policy` file in the table's directory: it follows `RENAME TABLE`
  and goes with `DROP TABLE`.

## Tested (2026-10-18; QuestDB 10.0.1 + this patch, outside Docker)

31 functional checks (syntax and errors, WAL and non-WAL conversion, ageing, late rows into Parquet
partitions, ENABLE/DISABLE/DROP, CTAS, RENAME, DROP TABLE, SHOW CREATE TABLE, mat views); data
identical before and after conversion for every column type (checksums, incl. decimal, arrays,
binary, uuid, long256); 40 s of ILP ingest at ~9k rows/s with 20 % O3 rows into the partitions being
converted: 356,500 rows sent = stored, no duplicates, no WAL apply stall; `kill -9` during an encode
recovers on restart; the pub/sub plugin starts and runs alongside. The Docker build itself (Maven
inside `docker compose build`) was not run in that session (no Maven Central access); the image
has been built since, see "Current validation".

## Limits

- A partition that keeps receiving O3 rows is retried until ingest leaves it alone for one encode.
- Non-WAL tables convert under the writer (an ILP writer waits for that one partition).
- Without cold storage, the policy file is per node: set it on each node. With cold storage, the
  agent shares it through the bucket (COLD_STORAGE.md).
- The plugin's `HISTOGRAM` (used by the Java TDS to count history) reads native partitions only, so
  Parquet history is counted over SQL there; push subscriptions are unaffected (they read the WAL).

## Current validation

10.2.0 (2026-12-05): all 31 checks of `questdb-patches/test/storage_policy.sh` pass on the
`questdb-pubsub:10.2.0-test` image (the "status counts conversions" check now polls, see the
lag above). The October 26 review passed all 31 functional checks on the 10.1.0 custom image.
The script exits nonzero when a check fails. The older results above remain historical (the review report is retired, see `docs/history/README.md`).
