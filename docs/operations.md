# Operations

Compose settings, Makefile targets, backup and restore, CI, the health check and the upgrade runbook.
The measurements behind the settings are in [performance.md](performance.md).

## docker-compose.yml

- Services `deephaven` (anonymous auth, `-Xmx12g`), `questdb` and `ingest` on network `quest_ntw`, all
  `restart: unless-stopped`. Deephaven and the ingest wait for QuestDB's healthcheck.
- **CPU and memory limits** (12-core host, set after an overload crash): `cpus:` questdb 6, deephaven 4,
  ingest 3. `mem_limit: 16g` + `memswap_limit: 16g` (no swap) on deephaven, `mem_limit: 1g` on the ingest; deephaven
  runs `-Xmx12g -XX:MaxDirectMemorySize=2g`, leaving ~2 GB for metaspace, stacks and CPython. No memory limit on
  questdb: it needs the page cache for mmap'd files. The ingest has `stop_grace_period: 30s`: it drains its queue
  and waits for QuestDB's last acknowledgements on stop, bounded at 20 s (20.4 s measured with QuestDB down).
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
  `QDB_TELEMETRY_DISABLE_COMPLETELY=true` (the first alone still wrote the local `sys.telemetry_wal`);
  `QDB_CAIRO_O3_PARTITION_MERGE_APPEND_ENABLED=false` (see the runbook notes below).
- **ingest env**: `INGEST_FLUSH` (default `10ms`), `INGEST_ORDERBOOKS` (default 1), `QUESTDB_PARTITIONS`; all
  variables: [ingest README](../docker/ingest/README.md#environment-variables). The ingest reads `./config` (mounted
  read-only at `/config`); a change is applied by `docker compose restart ingest`, after `make check-config`.
- Mounts and volumes: [architecture.md](architecture.md#persistence).

## Makefile

`make help` lists the targets. There is no `start` target: `make build && make up`, or `make rebuild` for a first
setup.

- `down` / `restart` go through `scripts/stack_down.py`: it finds every Compose project created from this checkout
  by its Docker labels (custom project names, overlays and env files included), stops the portal's personal and app
  containers and runs each original `down`. Volumes are kept and other checkouts are not touched. Preview with
  `python3 -B scripts/stack_down.py --dry-run`. `restart` then runs `docker compose up -d` (the base stack).
- `rebuild` and `clean` run `docker compose down -v`: the named volumes go, including the ingest spool
  `ingest-spool` (rows QuestDB has not yet acknowledged: stop the ingest cleanly and check the spool first, see
  [Ingest](#ingest)); `./data/questdb` is a bind mount and stays. `clean` asks first (`FORCE=1` skips).
- `build_with_drop` stops the ingest, drops `orderbooks_1s`, `perps_trades_10s`, `orderbooks` and `trades`, then
  builds (for tables created with the wrong timestamp type). The ingest stays stopped because a running one would let
  QuestDB auto-create the names again with microsecond timestamps; `make up` starts it and it recreates the tables.
- `test` checks that QuestDB, Deephaven and the main tables answer. `health` is the real health check (below).
- `pytest` runs `tests` (notebook libraries, ops scripts, the reference code) with pinned tool and library versions
  through `uvx`. `test-ingest` runs `scripts/ingest_checks.sh` in the pinned rust image (`RUST_IMAGE`), capped at
  4 CPUs / 8 GB, with the repository mounted read-only: `cargo fmt --check`, clippy with `-D warnings`, `cargo test`
  (a SKIPPED test fails: `tests/config.rs` compares the Rust loader with the Python reader and needs PyYAML);
  dependencies and build output stay in the volumes `ingest-test-cargo` / `ingest-test-target`. `format` = `uvx ruff format`.
- `check-config` validates `config/feeds.yaml` and `config/exchanges/*.yaml` with the built ingest image (all errors
  at once, then the plan); `ARGS=--online` also subscribes briefly and reports per symbol whether data or a refusal
  came back. `logs-ingest` follows the ingest logs.
- `lock-deephaven` regenerates the pinned dependency set (`constraints.txt`); deliberate upgrades only. The ingest's
  `Cargo.lock` is committed and every cargo call uses `--locked`; update it with `cargo update` inside the toolchain
  image and review the diff.
- `tenants-setup`, `tenants-up`, `tenants-down`, `sso-user`: the tenant stack ([portal README](../docker/portal/README.md));
  `cold-up`, `cold-down`: the cold-storage overlay.

## Backup and restore

- `make backup` = `CHECKPOINT CREATE` + an uncompressed `tar` of `data/questdb` into `backups/` (gitignored) +
  `CHECKPOINT RELEASE`. The newest `BACKUP_KEEP` tars are kept (default 7), pruned after a successful backup.
  `QDB_URL` and `QDB_TOKEN` point it at another or an authenticated QuestDB.
- Hold the checkpoint only for the copy, and compress afterwards: QuestDB keeps every rewritten partition version
  while a checkpoint is held, so the data directory grows quickly under write load
  ([measured](performance.md#questdb-cpu-and-disk)). Stopping the ingest first gives a smaller backup but pauses
  ingest; it is not needed for consistency.
- Nothing schedules it. Sample crontab line (daily 03:30):
  `30 3 * * * cd /path/to/deephaven-questdb && make backup BACKUP_KEEP=7 >> backups/cron.log 2>&1`
- `make restore-drill BACKUP=backups/<file>.tar` (`scripts/restore_drill.sh`) proves a backup is usable without
  touching the live stack: it unpacks into a temporary directory, starts a throwaway container `qdb-restore-drill`
  (ports 39000 / 39010 / 39812, `DRILL_PORT_BASE`), checks tables, view status, row counts, DEDUP keys and a pub/sub
  `SUBSCRIBE`, then removes both.
- `make restore BACKUP=backups/<file>.tar` stops QuestDB, moves the current contents into
  `data/questdb/.pre-restore-<timestamp>/` (delete it once the restore is verified), unpacks the backup, places
  QuestDB's `_restore` marker and starts QuestDB. It asks first (`FORCE=1` skips). Rows written after the backup
  are lost.

## CI

`.github/workflows/ci.yml`. Jobs run on every push and pull request unless noted; a newer run of the same ref
cancels the older one.

| Job | What it checks |
|---|---|
| `ruff` | format and lint of `docker/portal`, `data/deephaven/notebooks`, `docker/deephaven/app.d`, `scripts`, `tests` (the plugin test scripts are not covered) |
| `ingest-rust` | `docker/ingest` through `scripts/ingest_checks.sh` in the pinned `rust` image: fmt, clippy `-D warnings`, tests (fails on a SKIPPED test) |
| `ingest-deny` | `cargo deny`: licences (only permissive ones, `docker/ingest/deny.toml`), sources and banned crates block; advisories are reported only |
| `notebook-lib-py312` | `pytest tests` (notebook libraries, ops scripts, reference code) on Python 3.12 |
| `tds` | the pure-Java TDS core tests (`docker/deephaven/plugin/tds/test.sh`, JDK 25) |
| `portal` | portal unit tests (needs the built frontend and pydeephaven) |
| `static` | actionlint, shellcheck `-S warning`, hadolint of every Dockerfile (ignored rules: `.hadolint.yaml`), `docker compose config -q` of the compose files |
| `pip-audit` | known advisories of the pinned Python dependency sets (report only) |
| `docker-build` (pull requests, master, manual) | all four images built, without running them |
| `questdb-integration` (pull requests, master, manual) | the stock-flavor plugin image as a real QuestDB: the ingest image starts against it and must create every table and view and stop with exit 0, then `pubsub_checks.py`, `acl_checks.py` and the plugin unit checks |

Pins: base images as `tag@sha256` in every Dockerfile, the Maven `questdb-client` jar by sha256
(`QDB_CLIENT_SHA256` in `docker/deephaven/Dockerfile`, bump it with the version), third-party actions by commit,
tool versions in the jobs, the Rust toolchain image as `tag@sha256` (Makefile `RUST_IMAGE`, `ci.yml` twice and
`docker/ingest/Dockerfile` move together with `rust-version` in `Cargo.toml`), `cargo-deny` by version.
`.github/dependabot.yml` proposes weekly grouped bumps (Python, npm, cargo, docker, actions); pydeephaven, `questdb-rs` and
the Rust image are bumped by hand because code moves with them. `hub_multiwal.py` and `snapshot_limit.py` (plugin tests) stay manual:
they are timing and memory sensitive.

## Health check (`make health`, `scripts/health_check.py`)

Stdlib + QuestDB REST; unit tests `tests/ops/test_health_check.py`. Exit 1 with one line per
problem.

- **Freshness** per (table, venue) from `config/feeds.yaml` (every venue, perps included) and the `health` limits of the exchange files. Limits come from a measured hour:
  30 s books / bbo / liquidity, 60 s perps trades, 120 s spot trades, Hyperliquid books / liquidity 90 s;
  override with `--set age.<table>.<VENUE>=s`.
- **`ingest_stats`**: growth of rejections / discarded / resent per worker and channel (cumulative counters; the
  growth over `counter_window_min`, 5) and mean loop-lag p99 > 50 ms. `resent` is queried only if the column exists
  and an ingest restart counts as +N for the first 5 min.
- WAL lag > 1000 txns, suspended tables, materialized view status not valid.
- **Write amplification** on trades / orderbooks / bbo / perps_liquidity / orderbooks_1s / perps_trades_10s:
  p90 > 10 always, p99 > 10 only from `write_amp_min_samples` = 500 commits (the histogram restarts with QuestDB
  and a few samples make p99 the single worst merge); per table `--set write_amp_p99.<table>=N`.
- Free disk < 20 GB / 10 %, `data/questdb` > 10 GB; with `--pubsub` (`make health` does) a `SUBSCRIBE bbo`
  batch within 8 s (needs the questdb SDK, skipped without).
- `--orderbooks on|off|auto` (auto: `INGEST_ORDERBOOKS` from the environment, else from
  `docker inspect ingest`, best effort; off = no `orderbooks` freshness checks, one INFO line instead);
  `--ingest-container NAME` (env `INGEST_CONTAINER`) names the container auto inspects, e.g.
  `e2e-ingest` for a side stack, which otherwise reads the live one.
- `--json`, `--webhook URL` (POSTs only when unhealthy; nothing is sent by default).

## Upgrading QuestDB or Deephaven (runbook)

1. Bump the version ARGs: `QUESTDB_VERSION` (`docker/questdb/Dockerfile`: the release tag QuestDB is built from and
   the base image; `JDK_IMAGE` must match the Java in the image's `/app/release`), `DEEPHAVEN_IMAGE` /
   `QDB_CLIENT_VERSION` + `QDB_CLIENT_SHA256` (`docker/deephaven/Dockerfile`; `JDK_IMAGE` and `javac --release`
   must be at least the image's Java, 25 for Deephaven 43), the portal's `PYDEEPHAVEN_VERSION` (equal to the
   Deephaven version) and the IDE patch (`docker/portal/ide-patch/`: rebase onto the web-client-ui tag in the new
   image's `ui-version` meta tag, `curl :10000/ide/ | grep ui-version`). For QuestDB also the `questdb-rs` version
   in `docker/ingest/Cargo.toml` (the client of the server's QWP; Dependabot ignores its major / minor).
2. `docker compose build questdb deephaven ingest`. A compile error means an internal API moved; each plugin README's
   "Upgrading" section lists every API used.
3. QuestDB: diff the new image's `/docker-entrypoint.sh` JVM flags against the Dockerfile's CMD, and diff
   `io/questdb/cairo/SecurityContext.java` between the versions: a new read-type `authorize*` must be overridden
   in `AclSecurityContext`, or it bypasses grants.
4. Verify on a disposable container, never the live stack. The scripts take `QDB_HTTP` / `QDB_PUBSUB`; the writing
   ones refuse the default ports (8812, 9000, 9009, 9010, 10000) unless `QDB_TEST_ALLOW_DEFAULT_PORTS=1`.
   - QuestDB plugin: `docker/questdb/plugin/test/` (`pubsub_checks.py`, `acl_checks.py`, the others in its README).
   - Deephaven plugin: tables equal QuestDB (`docker/deephaven/plugin/test/verify.py`, the Java TDS checks in
     `test/tds/`), latency (`test/measure.sh`).
   - Portal: the access matrix in its README (allowed / denied / revoke mid-stream / token expiry / offboarding).
   - Ingest: `docker/ingest/tests/integration.py` against a disposable QuestDB (kill -9 of the writer, QuestDB stopped
     and killed, terminal rejection and recovery); it refuses the live ports.
   - Everything together: the disposable stack in [docker/e2e](../docker/e2e/README.md).
5. QuestDB source patch (`docker/questdb/questdb-patches/`: storage policies and the cold-storage writer steps). The
   image builds QuestDB from source at `QUESTDB_VERSION` with it (`QUESTDB_FLAVOR=stock` = the released image: no
   policies, no cold storage). If it no longer applies: clone questdb at the new tag, `git am` the patch, resolve,
   `git format-patch -1` back into `questdb-patches/`, rebuild, re-run `questdb-patches/test/storage_policy.sh` and
   the cold-storage tests (`docker/questdb/plugin/test/tier/`; `build-runtime.sh` makes a patched runtime without
   Maven).

Things that held for the last two upgrades and are easy to trip over:

- The Rust library `libquestdbr` is not prebuilt in QuestDB's source tree: the Dockerfile copies it from the stock
  image of the same tag and builds with `-DskipNative` (no cargo).
- A table created by 10.3.0 with minute partitions (`orderbooks`) cannot be opened by 10.2.0: rolling back needs a
  backup taken before the upgrade, or a wipe.
- 10.3.0 turned O3 merge-append on by default; compose turns it off (`QDB_CAIRO_O3_PARTITION_MERGE_APPEND_ENABLED=false`,
  [measurement](performance.md#questdb-1030-merge-append-and-partition-size-2026-12-14)).
- 10.3.0 answers unauthenticated HTTP only for Host names that public DNS cannot point at it (single-label names
  such as `questdb`, `localhost`, IPs, `.local` / `.internal` / `.test`) plus `QDB_HTTP_ALLOWED_HOSTS`; every client
  here uses `questdb` or `localhost`.

## Ingest

- Logs: `make logs-ingest` (`RUST_LOG`, default `info`). Health: `docker compose ps` shows the image's
  `ingest healthcheck`; `make health` and the `ingest_health` view (dashboard `ingest_dashboard.py`) show the feeds.
- A config change: `make check-config`, then `docker compose restart ingest` (the config is read at start only; the
  gap is the start sequence: spool, WAL, seeds).
- `INGEST_ORDERBOOKS=0` in the shell or `.env` and `docker compose up -d ingest` switches the books channels off.
- The spool: `docker run --rm -v <project>_ingest-spool:/s:ro alpine find /s -name 'sf-*'` lists frames QuestDB has
  not acknowledged yet (the volume name carries the compose project as prefix: `docker volume ls`). Nothing listed =
  everything published is confirmed; check it after a clean stop and before any `down -v`, `clean` or `rebuild`.

## Switching from the Python ingest to the Rust ingest

The one-time change from the `cryptofeed` container to the `ingest` service. The merge only changes files; run these
steps by hand, in order, on the live host. Container names are literal because the merged `docker-compose.yml` no
longer knows the old service.

**Precondition**: every exchange in `config/feeds.yaml` has an adapter in `docker/ingest/src/venues/` (`ingest run`
exits with code 2 and names the exchange otherwise), `make test-ingest` passes, and the Rust service has run beside the live stack
against a disposable QuestDB long enough to compare (`docker/ingest/tests/compare_live.py`, `docker/e2e`).

**Before** (any time before the stop):

1. `make backup` (QuestDB stays up). Keep the tar until the switch is verified.
2. `docker compose build ingest`: builds `questdb-ingest:latest`, a new image name; nothing running is touched.
3. `make check-config`, then `make check-config ARGS=--online`: both without errors, data for every symbol you expect.
4. Note the old image for the way back: `docker image ls | grep cryptofeed`. Do not run `docker image prune` or
   `make clean` until the switch is verified.

**Stop the old ingest cleanly, while QuestDB is up** (its last frames go to QuestDB):

5. `docker stop -t 30 cryptofeed`; `docker logs --tail 30 cryptofeed` shows a normal stop and
   `docker inspect -f '{{.State.ExitCode}}' cryptofeed` is not 137 (killed after the grace period).
6. Check its spool holds no unconfirmed data. The old volume is `<project>_cryptofeed-spool`
   (`docker volume ls | grep cryptofeed-spool`):
   `docker run --rm -v <that volume>:/s:ro alpine find /s -name 'sf-*'` prints nothing (`.lock*` files always stay).
   The new service uses another volume and sender id and never replays the old spool: listed files are rows that
   would be lost. If any are listed: `docker start cryptofeed`, wait a minute for QuestDB to apply them, repeat 5 and 6.

**Choose: keep or wipe the tables**

- **Keep** (default): `trades`, `orderbooks`, `bbo`, `perps_liquidity`, the views and their settings stay. The service
  starts its stamp above the newest stored `timestamp` and seeds its replay guard from the trades of the last 6 hours,
  so nothing overlaps or replays at the seam. It alters a table only where its state differs: `ingest_stats` gains
  `state`, `last_live_age_s`, `reconnects`, `book_errors`, `detail` (this ends the push subscriptions on
  `ingest_stats`: re-run `ingest_dashboard.py`), and a TTL or symbol capacity that differs is altered once. A
  `timestamp` that is not `TIMESTAMP_NS` stops the start with the table named. Partition sizes stay (a mismatch with
  `QUESTDB_PARTITIONS` is a warning). The old workers' rows in `ingest_stats` (`<host>-w0`, `<host>-writer`, ...)
  stay for their 30 days and show as stale in `ingest_health`.
- **Wipe**: the history is gone (`trades` 3 days, `bbo` 1 day, `orderbooks` 1 hour, `perps_liquidity` 3 days,
  `ingest_stats` 30 days); the backup of step 1 is the only copy. Use it for tables with a wrong timestamp type or to
  start without the old workers' rows. With QuestDB up and the old ingest stopped, via the web console or
  `curl -G localhost:9000/exec --data-urlencode "query=..."`, views first: `DROP VIEW IF EXISTS ingest_health`,
  `DROP MATERIALIZED VIEW IF EXISTS` for `orderbooks_1s`, `perps_trades_10s`, `perps_liquidity_1m`, then
  `DROP TABLE IF EXISTS` for `trades`, `orderbooks`, `bbo`, `perps_liquidity`, `ingest_stats`. The service creates
  all of them at its start. Deephaven push / TDS tables on them end: re-run the notebooks.

**Start the new service**

7. `docker compose up -d ingest`, then `docker rm cryptofeed` (compose lists the old container as an orphan until
   then). Tenant mode: `docker/portal/setup.sh` takes an existing `CRYPTOFEED_TOKEN` of `.env` over as `INGEST_TOKEN`.
8. `make logs-ingest`: schema, spool, WAL and seeds are reported without errors, then the feeds subscribe.

**Checks** (after two minutes):

9. `docker compose ps`: `ingest` healthy. `make health` exits 0.
10. `select worker, channel, state, rows from ingest_health order by 1, 2`: worker `ingest` / channel `writer` and one
    worker per exchange (lower case), `state` live.
11. `select max(timestamp) from trades` rises; this returns 0:
    `select count() from (select count() c from trades where timestamp > dateadd('m', -10, now()) group by exchange, symbol, trade_id) where c > 1`.
12. Deephaven: re-run `ingest_dashboard.py` and the dashboards you use; their tables tick.
13. When verified: `docker volume rm <project>_cryptofeed-spool`.

**The way back** (the old image is still on the host; no rebuild):

14. `docker stop -t 30 ingest` and check its spool is empty (see [Ingest](#ingest)): the old image cannot replay it.
15. `git switch --detach <first parent of the merge commit>`, then `docker compose up -d --no-build cryptofeed`.
    The old service reads the tables the new one wrote; the extra `ingest_stats` columns are ignored. Never run both
    at the same time: two writers stamp out of order and store rows twice.
16. If the data is wrong rather than the service: `make restore BACKUP=backups/<tar of step 1>` (rows written after
    the backup are lost).
