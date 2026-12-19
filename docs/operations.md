# Operations

Compose limits, Makefile targets, backup and restore, CI, the health check and the upgrade runbook.
Dated measurements behind the settings are in [performance.md](performance.md).

## docker-compose.yml

- Services `deephaven` (anonymous auth, `-Xmx12g`), `questdb` and `cryptofeed` on network `quest_ntw`, all
  `restart: unless-stopped`. Deephaven and cryptofeed wait for QuestDB's healthcheck.
- **CPU and memory limits** (12-core host, set after an overload crash): `cpus:` questdb 6, deephaven 4,
  cryptofeed 3. `mem_limit: 16g` + `memswap_limit: 16g` (no swap) on deephaven only, with
  `-Xmx12g -XX:MaxDirectMemorySize=2g` leaving ~2 GB for metaspace, stacks and CPython. No memory limit on
  questdb: it needs the page cache for mmap'd files. cryptofeed has `stop_grace_period: 30s` (the shared writer
  drains on stop).
- **Log rotation**: `json-file`, 3 x 50 MB through the YAML anchor `x-service-defaults` (also in
  `docker-compose.tenants.yml` / `.cold.yml`; the portal's per-user and app containers get the same `LogConfig`).
- **Deephaven JVM options** (`START_OPTS`): `-DUpdateGraph.minimumCycleDurationToLogMillis=1000`,
  `-DPeriodicUpdateGraph.targetCycleDurationMillis=250` (the default 1000 ms quantised every update to a 1 s
  tick), `-Dbarrage.minUpdateInterval=100` (the web UI never requests an update interval, so the server's 1000 ms
  default quantised every browser table; `requestRefresh()` starts a cycle at once, so pushed tables are not
  bounded by the 250 ms cycle), `-Ddeephaven.application.dir=/app.d` (Application Mode: `crossarb.app` runs the
  crossarb dashboard at start).
- **QuestDB env**: worker pools 2 (network) / 4 (write) / 4 (query), WAL apply 2, materialized-view refresh 1,
  query-progress and INFO logging off; `QDB_CAIRO_WRITER_DATA_APPEND_PAGE_SIZE=1M` (existing partitions shrink only
  as they are rewritten or rolled over by TTL); `QDB_TELEMETRY_ENABLED=false` with
  `QDB_TELEMETRY_DISABLE_COMPLETELY=true` (the first alone still wrote the local `sys.telemetry_wal`). Parquet/ZSTD
  conversion of old non-view partitions is possible but not enabled.
- cryptofeed env: `QUESTDB_AUTO_FLUSH_MS=50`, `INGEST_ORDERBOOKS` (default 1), `QUESTDB_SF_DIR` (spool volume).
  See [INGEST.md](../docker/cryptofeed/INGEST.md).
- `./data/deephaven` is mounted at `/data/storage` (notebooks at `/data/storage/notebooks`, on PYTHONPATH);
  `./data/questdb` is the QuestDB data (gitignored).

## Makefile

`build`, `build_with_drop`, `up`, `down`, `rebuild`, `restart`, `clean`, `ps`, `logs`, `logs-dh`, `logs-qdb`,
`logs-cf`, `test`, `pytest`, `health`, `urls`, `format`, `backup`, `restore`, `restore-drill`, `lock-cryptofeed`,
`lock-deephaven`, `cold-up`, `cold-down`, `tenants-setup`, `tenants-up`, `tenants-down`, `sso-user`. There is no
`start` target: `make build && make up` (or `make rebuild`).

- `down` / `restart` go through `scripts/stack_down.py` (every Compose project of this checkout; preview with
  `python3 -B scripts/stack_down.py --dry-run`); `restart` then runs `docker compose up -d`.
- `rebuild` runs `down -v` (removes the ingest spool volume; `./data/questdb` stays). `clean` asks (`FORCE=1`
  skips) and removes the compose volumes. `build_with_drop` drops `orderbooks_1s`, `perps_trades_10s`,
  `orderbooks` and `trades` first (wrong timestamp type on tables); init recreates them.
- `pytest` runs `docker/cryptofeed/tests` with pinned tool and library versions through uvx. `format` =
  `uvx ruff format`.
- `lock-cryptofeed` / `lock-deephaven` regenerate the pinned dependency sets (deliberate upgrades only).

## Backup and restore

`make backup` = `CHECKPOINT CREATE` + an uncompressed `tar` of `data/questdb` into `backups/` (gitignored) +
`CHECKPOINT RELEASE`. The newest `BACKUP_KEEP` tars are kept (default 7), pruned after a successful backup. No
cron is installed; sample line (daily 03:30): `30 3 * * * cd /path/to/deephaven-questdb && make backup BACKUP_KEEP=7 >> backups/cron.log 2>&1`.
Hold the checkpoint only for the copy: QuestDB keeps every rewritten partition version meanwhile (measurements in
[performance.md](performance.md)); stopping cryptofeed first gives a lean backup but pauses ingest, and is not
needed for consistency.

`make restore BACKUP=backups/<f>.tar` stops questdb, moves the old contents into
`data/questdb/.pre-restore-<ts>/` (delete once verified), unpacks, places QuestDB's `_restore` marker and starts
questdb; the directory itself stays (Dropbox ignore xattr). Rows written after the backup are lost.

`make restore-drill BACKUP=...` (`scripts/restore_drill.sh`) restores into a throwaway container
`qdb-restore-drill` on ports 39000/39010/39812 and verifies tables, view status, row counts, DEDUP keys and a
pub/sub `SUBSCRIBE`; it passed on 10.2.0 and 10.3.0 (it waits up to 60 s for views still `refreshing` after the start).

## CI (`.github/workflows/ci.yml`)

Jobs and what they check are tabulated in the [README](../README.md#operations-and-tests). Notes (Dockerfile lint rules ignored and why: `.hadolint.yaml`): runs of one ref
cancel each other; third-party actions are pinned by SHA, `actions/*` by major; tool versions in the `static`
and `pip-audit` jobs are pinned; `.github/dependabot.yml` proposes weekly grouped bumps; base images are pinned as
`tag@sha256` in every Dockerfile, and `docker/deephaven/Dockerfile` also checks the Maven jar sha256
(`QDB_CLIENT_SHA256`, bump with the version). `QUESTDB_TEST_HOST` / `QUESTDB_TEST_PORT` redirect the
`integration` and `simulation` suites; on the default ports they refuse to run unless `QDB_TEST_ALLOW_DEFAULT_PORTS=1` (`make pytest` is unit only, `make pytest-integration` needs a disposable QuestDB). `hub_multiwal.py` and `snapshot_limit.py` stay
manual.

## Health check (`make health`, `scripts/health_check.py`)

Stdlib + QuestDB REST; unit tests `docker/cryptofeed/tests/unit/test_health_check.py`. Exit 1 with one line per
problem.

- **Freshness** per (table, venue) from `feeds.yaml` plus the 5 perps venues. Limits come from a measured hour:
  30 s books / bbo / liquidity, 60 s perps trades, 120 s spot trades, Hyperliquid books / liquidity 90 s;
  override with `--set age.<table>.<VENUE>=s`.
- **`ingest_stats`**: growth of rejections / discarded / resent (cumulative counters; the growth over
  `counter_window_min`, 5) and mean loop-lag p99 > 50 ms. `resent` is queried only if the column exists and a
  cryptofeed restart counts as +N for the first 5 min.
- WAL lag > 1000 txns, suspended tables, materialized view status not valid.
- **Write amplification** on trades / orderbooks / bbo / perps_liquidity / orderbooks_1s / perps_trades_10s:
  p90 > 10 always, p99 > 10 only from `write_amp_min_samples` = 500 commits (the histogram restarts with QuestDB
  and a few samples make p99 the single worst merge); per table `--set write_amp_p99.<table>=N`.
- Free disk < 20 GB / 10 %, `data/questdb` > 10 GB; with `--pubsub` (`make health` does) a `SUBSCRIBE bbo`
  batch within 8 s (needs the questdb SDK, skipped without).
- `--orderbooks on|off|auto` (auto: `INGEST_ORDERBOOKS` from the environment, else from
  `docker inspect cryptofeed`, best effort; off = no `orderbooks` freshness checks, one INFO line instead);
  `--cryptofeed-container NAME` (env `CRYPTOFEED_CONTAINER`) names the container auto inspects, e.g.
  `e2e-cryptofeed` for a side stack, which otherwise reads the live one.
- `--json`, `--webhook URL` (POSTs only when unhealthy; nothing is sent by default).

## Upgrading QuestDB or Deephaven (runbook)

1. Bump the version ARG: `QUESTDB_VERSION` (`docker/questdb/Dockerfile`: the release tag QuestDB is built from, and
   the base image; `JDK_IMAGE` must match the Java in the image's `/app/release`), `DEEPHAVEN_IMAGE` /
   `QDB_CLIENT_VERSION` (`docker/deephaven/Dockerfile`; `JDK_IMAGE` and `javac --release` there must be at least
   the image's Java, 25 for Deephaven 43), the portal's `PYDEEPHAVEN_VERSION` and the IDE patch
   (`docker/portal/ide-patch/`: rebase onto the web-client-ui tag in the new image's `ui-version` meta tag, e.g.
   `curl :10000/ide/ | grep ui-version`).
2. `docker compose build questdb deephaven`. A compile error = an internal API moved; each plugin README's
   "Upgrading" section lists every API used. Fix in `plugin/{common,push,tds}/src`, rebuild.
3. QuestDB: diff the new image's `/docker-entrypoint.sh` JVM flags against our CMD; diff
   `io/questdb/cairo/SecurityContext.java` between versions (a new read-type `authorize*` must be overridden in
   `AclSecurityContext`, or it bypasses grants).
4. Verify: Deephaven tables equal QuestDB (`docker/deephaven/plugin/test/verify.py`, the Java TDS checks in
   `docker/deephaven/plugin/test/tds/`, `docker/questdb/plugin/test/`: `pubsub_checks.py`, `acl_checks.py`, all
   with `QDB_HTTP` / `QDB_PUBSUB` so they run against a disposable container, never the live stack;
   the writing ones refuse the default ports 8812/9000/9009/9010/10000 unless `QDB_TEST_ALLOW_DEFAULT_PORTS=1`, and
   take ILP / pub/sub from the HTTP port + 9 / + 10), latency
   (`docker/deephaven/plugin/test/measure.sh`), and the access matrix in `docker/portal/README.md` (allowed /
   denied / revoke mid-stream / token expiry / offboarding).
5. QuestDB source patches (`docker/questdb/questdb-patches/`, today storage policies incl. the cold-storage
   writer steps; `docker/questdb/STORAGE_POLICY.md`, `COLD_STORAGE.md`): the image builds QuestDB from source at
   `QUESTDB_VERSION` with them (`QUESTDB_FLAVOR=stock` = released image, no policies, no cold storage). If one no
   longer applies, rebase it: clone questdb at the new tag, `git am` the patch, resolve, rebuild, re-run the
   policy checks (`questdb-patches/test/storage_policy.sh`) and the cold-storage tests
   (`docker/questdb/plugin/test/tier/`: `build-runtime.sh` makes a patched runtime without Maven),
   `git format-patch -1` back into `questdb-patches/`. 10.2.0 notes: the Rust library `libquestdbr` is no
   longer prebuilt in the source tree, so the Dockerfile copies it from the stock image of the same tag and builds
   with `-DskipNative` (no cargo); WAL partitions convert through QuestDB's `PartitionCompactionRequestQueue` (the
   patch's own three-step encode used `TableWriter` methods 10.2.0 removed). `build-runtime.sh` compiles only
   the patched files against the stock runtime, so it needs no Rust either.
   10.3.0 notes (2026-12-14): `JDK_IMAGE` unchanged (`/app/release` JAVA_VERSION 25.0.5.1), `/docker-entrypoint.sh`
   JVM flags unchanged, `libquestdbr` still not prebuilt (same `-DskipNative` route), QuestDB's own pom pins
   questdb-client 1.3.13 (now `QDB_CLIENT_VERSION`). The patch needed two conflict resolutions: 10.3.0 split
   O3PartitionJob's Parquet rewrite decision into `isRewriteForced` (the remote-partition clause moved there) and
   TableReader now decides remote sources with `isRemoteSource` / partition frame states (the cold-tier "fail
   instead of stub" checks were rebased onto it, guarded to `state == 0`). Plugin: one new `SecurityContext`
   method, `authorizeAutoCreateOwner()` (QWP ingestion calls it before auto-creating a table or column; the
   read-only base denies it, `AclSecurityContext` now allows it to writers), and the tier's `Partitions.range`
   understands the new `N MINUTES` partitions (directory names `yyyy-MM-ddTHHmm`). New server-wide default
   `cairo.o3.partition.merge.append.enabled` (true since 10.3.0): compose sets
   `QDB_CAIRO_O3_PARTITION_MERGE_APPEND_ENABLED=false` after an A/B (on = ~20% less CPU, but 2x write IOs and
   column files in 4 KB extents, questdb/questdb#8849; [performance.md](performance.md)). `orderbooks` is
   PARTITION BY 5 MINUTES since 10.3.0 (a table created by 10.3.0 with minute partitions cannot be opened by
   10.2.0: roll back with a backup taken before the upgrade, or wipe). New HTTP checks: without authentication the
   server answers only Host names that public DNS cannot point at it (single-label such as `questdb`,
   `localhost`, IPs, `.local` / `.internal` / `.test` / `.home.arpa`) plus `http.allowed.hosts`
   (`QDB_HTTP_ALLOWED_HOSTS`); browsers need a same-origin request or `http.browser.allowed.origins`.
6. Deploying the shared-writer rename (socket `/tmp/qdb-writer.sock`, sender id `ingest-writer`, worker
   `<host>-writer`; before: `qdb-books.sock`, `ingest-books`, `<host>-books`): the sender id names the writer's
   store-and-forward directory (questdb SDK 6.1.0: `$QUESTDB_SF_DIR/<sender_id>-<pool slot>`, i.e.
   `/var/spool/qdb/ingest-books-ingest-0` in the
   `cryptofeed-spool` volume), so rows the old writer had not got confirmed would be orphaned. Stop cryptofeed
   cleanly while QuestDB is up (`docker compose stop cryptofeed`: the graceful stop flushes and QuestDB
   confirms), check the old spool dir is empty, then start the new image. `make clean` / `make rebuild` only after
   that: they delete the spool volume. Check (the compose service, so it uses the same volume; prints nothing
   when no unconfirmed row is left; `.lock` / `.lock.pid` always stay and are excluded):
   `docker compose run --rm --no-deps --entrypoint find cryptofeed /var/spool/qdb -path '*/ingest-books*' -type f -size +0 ! -name '.lock*'`
   If it prints `sf-*.sfa` / `sf-manifest.bin` files, start the OLD image again with QuestDB up (it replays
   them), stop it cleanly and check again. Verified on the e2e stack (old image killed while QuestDB was
   paused: 5 files listed; old image started and stopped cleanly: none). The check this runbook first gave
   (`find /var/spool/qdb/ingest-books ...`) named a directory that does not exist and so always passed. `ingest_stats` rows under `<host>-books` age out (30 days).

Facts of the 2026-12-05 upgrade (QuestDB 10.2.0 / Deephaven 43.1: image contents, tested APIs): see
[CURRENT_STATUS.md](CURRENT_STATUS.md) and the Dockerfiles; the Deephaven 43.1 image has Java 25, Python 3.14.4
(numpy 2.5, pandas 3.1, pyarrow 26), deephaven-plugin-ui 0.44.1, plotly-express 0.22.0, web-client-ui v1.34.2.
`docker/deephaven/Dockerfile` pip-installs questdb and `deephaven-plugin-tradingview-lightweight==0.1.0` (alpha);
exact versions in `docker/deephaven/constraints.txt` (ConnectorX, SQLAlchemy and psycopg2 are gone with the
Postgres path). `docker/cryptofeed/Dockerfile` is python:3.13 (cryptofeed 3.x needs it) and overwrites cryptofeed's
`exchanges/coinbase.py` with `src/coinbase.py`, the no-auth hack: it keeps the public Coinbase Exchange feed
(`wss://ws-feed.exchange.coinbase.com`: `matches`, `level2_batch`, `ticker`) instead of upstream's Advanced Trade
client. It is ported to cryptofeed 3.0.1 and the build fails on another version; on a cryptofeed upgrade re-port
it (diff against the new upstream `coinbase.py`).
