# Cold storage: old partitions in one shared bucket

This repository implements `TO REMOTE` / `DROP REMOTE` storage-policy stages in
its custom QuestDB 10.2.0 build. Once a partition is old enough, one node uploads it to an S3 bucket. From then on every
node serves it from that bucket, so a two- or three-node setup keeps one copy of its history
instead of one per node. Each node keeps about 1 KB on local disk per remote partition.

**Off by default.** The base stack has no storage policy and `QDB_TIER_ENABLED` is unset, so
`SELECT tier_status()` answers "cold storage is not enabled". Local Parquet needs only a policy
(`ALTER TABLE t SET STORAGE POLICY(TO PARQUET 1 DAY)`, see [STORAGE_POLICY.md](STORAGE_POLICY.md));
the remote stages need `make cold-up` first (below). Code: `docker/questdb/plugin/src/main/java/qdb/tier/`
plus the patch's `RemotePartitions`. In 10.2.0 the WAL-table `TO PARQUET` step goes through
QuestDB's own compaction job (`tryRequestParquetConversion`); the remote stages are unchanged.

```sql
ALTER TABLE trades SET STORAGE POLICY(TO PARQUET 1 DAY, TO REMOTE 7 DAYS, DROP REMOTE 1 YEAR);

SELECT * FROM storage_policies();      -- to_parquet, to_remote, drop_remote, conversion status
SELECT name, isParquet, isRemotelyServed, diskSize FROM table_partitions('trades');
SELECT tier_status();                  -- this node: leader?, last cycle, per-table counts (JSON)
SELECT * FROM tier_log ORDER BY ts DESC;   -- what the agent did on this node
```

| Stage | What happens | Done by |
|---|---|---|
| `TO PARQUET n` | The partition is converted to Parquet in place. | QuestDB's storage policy job (STORAGE_POLICY.md), on every node |
| `TO REMOTE n` | One node uploads the Parquet file. Every node then switches its copy to the uploaded file. | The `qdb.tier` agent |
| `DROP REMOTE n` | The partition is dropped on every node, and its object is deleted once no node reads it. | The `qdb.tier` agent |

`TO REMOTE` without `TO PARQUET` converts at the `TO REMOTE` age. `DROP LOCAL` is rejected,
because a remote partition keeps no local data anyway. Use `TTL` for local-only retention.
Ages use QuestDB's TTL rule: a stage is due once the partition's start is that far behind the
table's newest row, capped at the wall clock.

## Quick start (local stand-in bucket)

```bash
make cold-up        # docker compose -f docker-compose.yml -f docker-compose.cold.yml up -d --build
```

`docker-compose.cold.yml` adds a local S3 server (rclone's, on a volume) and turns cold storage on
in the QuestDB container. Inside the container, rclone mounts the bucket read-only at
`/mnt/qdb-cold`, which needs `/dev/fuse` and `CAP_SYS_ADMIN`. For a real deployment, point
`QDB_TIER_S3_*` at AWS S3, MinIO, R2 or GCS and drop the `s3` service.

## How it works

- **One uploader (the leader).** The nodes hold a lease in the bucket (`_qdb/leader.json`).
  - The leader uploads each partition whose `TO REMOTE` age has passed and whose Parquet file has
    been unchanged for `QDB_TIER_SEAL_SECONDS`.
  - Each upload goes to an immutable, content-addressed key:
    `<prefix><table>/<partition>/data-<sha256>.parquet`.
  - The leader records the upload in the table's manifest (`<table>/_qdb/manifest.json`). The
    entry holds the row count, an ordered digest of every row, the column layout, and a fingerprint
    of each SYMBOL column's symbol table.
  - If the leader stops renewing the lease, another node takes over within `QDB_TIER_LEASE_SECONDS`.
  - Every leader-only write (upload, manifest change, delete) first checks that the lease still
    has at least half its length to run and renews it otherwise, so a leader whose cycle outruns
    its lease (a large upload) stops before a second leader can start.
- **Every node adopts a manifest entry the same way, leader included.**
  1. The node keeps its own copy if that copy doesn't hold exactly the entry's rows (`diverged`).
  2. It refuses the entry if its column layout differs, or if its symbol tables differ from the
     uploader's. Parquet partitions store symbol keys, and each node resolves them through its own
     symbol table. A refused partition is listed under `failed` and stays local.
  3. QuestDB switches the partition to the remote file in one writer transaction
     (`RemotePartitions.switchToRemote`). The transaction writes a new partition version whose
     `data.parquet` links into the mount, generates `_pm` from it, and sets the partition's
     remote flag. It refuses if the partition changed after the node checked its rows: the node
     takes the partition's version (name txn, row count, data version = Parquet file size or
     native data seqTxn) before checking, and the switch compares it, so an `UPDATE`, a late row
     or a conversion in between is caught and retried next cycle.
  4. Readers of the old version finish on it, then QuestDB purges it. A query never sees the
     partition missing; this is tested with concurrent queries.
  5. The node reads the partition back. If it differs from the entry, the node switches back and
     reattaches its old copy. That copy is kept as hard links until the read-back passes, and the
     switch is recorded in `.tier/pending.json` first, so a crash between switch and read-back is
     finished (verified, or rolled back) by the next cycle after restart.
- **A node without the partition** (a gap, or a late joiner) attaches it straight from the bucket,
  flags it remote, and reads it back; until then it is pending like a switch.
- **Late rows into a remote partition** rewrite it into a new local version (QuestDB never writes
  to the read-only file). The leader uploads the new version under a new key, the others switch
  to it, and the old object is garbage-collected.
- **The storage policy is cluster-wide.** `ALTER TABLE ... SET STORAGE POLICY` on any node writes
  that node's `_storage_policy` file. The agent publishes it to `_qdb/policies.json`, and every
  other node writes it into its own file. The policy therefore survives a leader change, and every
  node's job converts on time.
- **GC.** The leader deletes an object once it has been out of the manifest for
  `QDB_TIER_GC_GRACE_SECONDS`, provided neither a node's heartbeat (`_qdb/nodes/<node>.json`) nor
  the newest snapshot still lists it. Orphans, such as an upload whose manifest write failed, are
  retired the same way; superseded snapshot tars too. A node silent for longer than
  `QDB_TIER_NODE_TIMEOUT_SECONDS` (7 days) no longer protects its objects: on return it checks
  every object it reads, logs `missing_object` and lists them in `tier_status()`; re-bootstrap it.
- **Bootstrap.** `SELECT tier_snapshot()` uploads a `CHECKPOINT` of the node as a tar. Remote
  partitions are symlinks in the tar, so it holds only hot data. A new node started with
  `QDB_TIER_BOOTSTRAP=true` on an empty volume unpacks the newest snapshot before QuestDB opens the
  database, and QuestDB recovers it from the checkpoint. The new node gets the snapshot source's
  symbol tables, so take snapshots on a node with `failed = 0`.
- **Outage.** If S3 is unreachable, the agent steps down and changes nothing. Remote partitions
  stay readable from the mount's local cache: a whole-file LRU of `QDB_TIER_CACHE_SIZE`. A remote
  partition that cannot be read (not cached during an outage, or the mount is down) fails the
  query with `remote partition is not readable, check the cold storage mount`; the node stays up,
  and the same query works again once the mount is back.
- **Rehydrate** (`tier_rehydrate`, rollbacks) copies the remote file outside the table writer
  and only moves the finished copy in under it, so WAL apply is never held up by a download.

Bucket layout under `QDB_TIER_S3_PREFIX`:

```
_qdb/leader.json   _qdb/policies.json   _qdb/nodes/<node>.json   _qdb/snapshots/{latest.json,*.tar}
<table>/_qdb/manifest.json   <table>/<partition>/data-<sha>.parquet
```

The Parquet files are standard Parquet, so DuckDB, Spark and similar engines can read
`<prefix><table>/*/*.parquet`. Read the manifest to skip versions that GC has not deleted yet.

## SQL

| | |
|---|---|
| `ALTER TABLE t SET STORAGE POLICY(...)`, `DROP / ENABLE / DISABLE STORAGE POLICY` | QuestDB syntax. `DISABLE` pauses uploads and drops, but adoption of uploaded partitions continues. |
| `storage_policies()` | Adds the `to_remote` and `drop_remote` columns. |
| `table_partitions(t)` | `isRemotelyServed` = served from the bucket. |
| `tier_status()` | This node: lease, last cycle, and per table `manifest / remote / uploaded / adopted / dropped / waiting / diverged / failed`. |
| `tier_run()` | Runs a cycle now and returns its summary (admin). |
| `tier_snapshot()` | Uploads a bootstrap snapshot of this node (admin). |
| `tier_rehydrate(t, p)` / `tier_release(t, p)` | Copies a partition back to local disk and pins it on this node. `tier_release` unpins it (admin). |
| `tier_log` | Per-node event table (30-day TTL): `policy, upload, adopt, rollback, restore, drop, gc, lease, snapshot, diverged, ...`. |

## Settings (environment, or `-Dtier.*`)

| Variable | Default | |
|---|---|---|
| `QDB_TIER_ENABLED` | `false` | master switch |
| `QDB_TIER_S3_ENDPOINT` / `_REGION` / `_BUCKET` | `https://s3.amazonaws.com` / `us-east-1` / required | path-style addressing |
| `QDB_TIER_S3_PREFIX` | `questdb/` | one cluster per prefix |
| `QDB_TIER_S3_ACCESS_KEY` / `_SECRET_KEY` (+`_FILE`) | | |
| `QDB_TIER_NODE` | hostname | unique per node |
| `QDB_TIER_ROLE` | `auto` | `follower` = never takes the lease |
| `QDB_TIER_MOUNT` | `/mnt/qdb-cold` | the bucket root, read-only, same path on every node |
| `QDB_TIER_MOUNT_MODE` | `rclone` | `external`: you provide the mount (e.g. mountpoint-s3 on the host, bind-mounted) |
| `QDB_TIER_CACHE_SIZE` / `_CACHE_DIR` | `20G` / `/var/cache/qdb-tier` | rclone's local file cache |
| `QDB_TIER_INTERVAL_SECONDS` | `60` | agent cycle |
| `QDB_TIER_SEAL_SECONDS` | `600` | a Parquet file must be this quiet before upload |
| `QDB_TIER_LEASE_SECONDS` | `120` | |
| `QDB_TIER_GC_GRACE_SECONDS` | `86400` | |
| `QDB_TIER_NODE_TIMEOUT_SECONDS` | `604800` | a node silent this long no longer holds back GC |
| `QDB_TIER_BOOTSTRAP` | `false` | restore an empty node from the newest snapshot |
| `QDB_TIER_CONVERT` | `auto` | the agent converts only if QuestDB's policy job is off |
| `QDB_TIER_CREATE_BUCKET` | `false` | entrypoint creates the bucket (local stand-ins) |

The S3 credentials need Get/Put/Delete/List on the prefix. AWS S3, MinIO and R2 honour
conditional writes (`If-None-Match` / `If-Match`), which turns the lease and the manifest
updates into compare-and-swap. On stores that ignore them (rclone's server, some gateways), the
agent reads the lease back after a 2-second pause, so two contenders settle on one leader.

## Tested (2026-10-22, QuestDB 10.0.1 + questdb-patches, outside Docker; `plugin/test/tier/`)

All checks below were run with two nodes, then three, sharing one bucket (rclone's S3 server)
through a read-only rclone mount. `e2e.py` passed 61 of 61 checks in 3 consecutive runs:

- **Policy:** syntax, validation and `SHOW CREATE TABLE` round-trip. The policy reaches the other
  node through the bucket.
- **Exactness:** data is exact after upload and after adoption, whether the local copy was native
  or Parquet, also while the node's own policy job converts the same partitions (a partition that
  changes under the adoption is retried).
- **No gap:** about 150 concurrent queries ran during 13 partition switches, and none came back
  short.
- **Remote partitions:** `isRemotelyServed` is set. `DETACH` of a remote partition is refused and
  the table is not suspended.
- **Symbol tables:** with a table whose symbol tables differ between nodes, the mismatch is
  refused before switching and the data stays exact.
- **Late rows:** a late row into a remote partition with several row groups produces a local
  rewrite, a re-upload, adoption by the other node, and GC of the old object.
- **Schema change:** after `ADD COLUMN`, a late row produces a re-upload, adoption, and correct
  values and column tops.
- **Rollback:** a forced read-back failure puts the node's own copy back, exact and local, with no
  backups or pending entries left.
- **Crash safety:** the process is killed right after a switch, before the read-back; after the
  restart the pending switch is verified and kept.
- **Mount gone:** queries on remote partitions fail with an error, the node stays up, and the same
  query is exact again once the mount is back, without a restart.
- **Rehydrate / release** work.
- **S3 outage:** reads are still exact from the cache, the agent steps down, and nothing changes.
- **Leader failover:** a policy change on the new leader causes `DROP REMOTE` on both nodes, new
  uploads, and the old leader rejoining as a follower with identical data.
- **Bootstrap:** a third node bootstrapped from a snapshot serves everything exactly, including
  the table the other follower refused.
- **Guard:** `TO REMOTE` is rejected on a node without cold storage.

`stress.py`: for 90 s, about 2,800 inserts went to both nodes, a third of them late rows into old
(remote) partitions, while the agents cycled. Row counts and values were exact on both nodes, no
table was suspended, and the 13 remote partitions converged on both. The storage-policy checks
(`questdb-patches/test/storage_policy.sh`) pass 31 of 31 on the same build.

**Not run in that 10.0.1-era session (historical):** the Docker build and `docker-compose.cold.yml`
(no registry or Maven access there; the image and the in-image tests ran later, see "Current
validation"), real AWS/MinIO, and cold storage with `qdb.acl` on.

## Differences from Enterprise and limits

- **The mount serves remote files.** Enterprise reads remote Parquet with its own range-reading
  decoder (the hook is `CairoConfiguration.newParquetPartitionDecoder`). Here a read-only FUSE
  mount serves them, so the first query of a cold partition downloads the whole file into the
  mount's cache.
- **Symbol tables must match.** Nodes whose symbol tables differ from the uploader's keep their
  local copies (`failed`). This happens when symbols were first seen in a different order, for
  example with independent ingest started at different times. Bootstrap such a node from a
  snapshot instead.
- **`ALTER COLUMN TYPE` on a column with remote partitions is refused by QuestDB.** Rehydrate the
  partitions first. `ADD COLUMN` and `DROP COLUMN` work.
- **`DETACH` of a remote partition is refused.** Use `tier_rehydrate` first.
- **Snapshots are uploaded in one PUT** (an S3 single PUT is limited to 5 GB). They hold hot data
  only.
- **Cold storage needs the patched QuestDB** (`QUESTDB_FLAVOR=patched`, the default). With
  `QUESTDB_FLAVOR=stock` and `QDB_TIER_ENABLED=true`, the server refuses to start.

## Current validation and data-loss fix

The October 26 review fixed the case where an already-expired local partition
could be dropped before upload. `DROP REMOTE` now requires a verified remote
partition with no pending adoption; expired local data goes through upload and
adoption before a later cycle can drop it. This does not replace local TTL.

On the 10.2.0 test image (2026-12-05) `e2e.py` passed (ALL PASSED, 302 s) and `stress.py` passed
(2,284 inserts, 761 late into old partitions, 27,364 rows exact on both nodes, A == B).
On the 10.1.0 image, 61 functional checks passed, followed by a stress run with
3,263 inserts (1,087 late writes), equal values and exactly 28,343 rows on both
nodes. These are bounded test results, not proof against all failures. The
[review report](../../docs/review-2026-10-26/report.txt) summarizes the evidence (raw logs removed).
