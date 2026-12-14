# Current stack: architecture and operations

Documentation snapshot: **October 26, 2026**, updated for the **December 5, 2026** QuestDB 10.2.0 / Deephaven 43.1 upgrade (see the validation entry below). Source configuration defines defaults;
the review logs record what was tested. Neither is a continuous health guarantee.

## Components and versions

| Component | Version / image | Role |
|---|---|---|
| QuestDB | `questdb-pubsub:10.2.0` | Custom source build plus storage-policy patch and pubsub/ACL/tier plugin |
| Deephaven | `deephaven-qdb:43.1` | `ghcr.io/deephaven/server-ui:43.1` plus the Java push plugin and notebook dependencies |
| Ingest | cryptofeed 3.0.1; Python 3.13.16 | Supervised market-data workers |
| Python QuestDB SDK | 6.1.0 | Ingest and Arrow query client |
| Java QuestDB client | 1.3.12 | Deephaven plugin QWP client |
| Portal | repository Python service; pydeephaven 43.1.0 | User/container lifecycle, notebook tools, apps, chat/MCP |
| Traefik | `traefik:v3.6` | Browser routing and forward-auth chain |
| oauth2-proxy | `v7.12.0` | OIDC browser sessions |
| Keycloak / PostgreSQL | Keycloak 26.4 / PostgreSQL 17 | Optional bundled identity provider and its database |
| Cold-store development service | rclone 1.71.1 | Optional local S3-compatible endpoint |

Dockerfiles and dependency constraints are the authoritative version pins. The
portal installs pydeephaven 43.1.0 (releases up to 42.7 needed a `bitstring==4.3.1` pin; 43.x does not). Both Java
plugins compile against the runtime used by their final image. A QuestDB version
change also requires rebasing `questdb-patches/0001-storage-policies.patch`.

## Ingestion and storage

`feeds.yaml` is read at worker startup. The supervisor initializes tables, builds
a shard plan and starts worker processes plus the separate perps process. The
checked-in spot feeds cover Coinbase, Kraken and Bitstamp; the perps process covers
Deribit, OKX, Hyperliquid, Bybit and Binance USDT-M. Actual availability depends on
venue connectivity and configured symbols. Coinbase uses the repository's public
Exchange WebSocket adapter.

Trades and top-of-book rows are written through the QuestDB SDK. The default configuration
uses QWP on port 9000 with a **50 ms flush interval**. `QUESTDB_PROTOCOL=http`
selects ILP/HTTP. Unacknowledged rows use the `cryptofeed-spool` volume. Top-of-book rows (channel `quotes`, table `bbo`) skip
unchanged values; spot book snapshots default to 20 levels and a 50 ms conflation
interval. Worker metrics are emitted every 10 seconds. See the
[ingestion guide](../docker/cryptofeed/INGEST.md) for controls and scaling.

Schema creation lives in `docker/cryptofeed/src/init_questdb_tables.py`:

| Object | Contents | Partition / retention defaults |
|---|---|---|
| `trades` | Spot/perps trades, normalized size and notional | HOUR, WAL; 3 DAYS (`QUESTDB_RETENTION`); dedup on timestamp/exchange/symbol/trade_id |
| `bbo` | Top of book (spot Coinbase/Kraken, Hyperliquid perps): bid/ask prices and sizes; server timestamp + `receipt_timestamp` | HOUR, WAL; 1 DAYS (`QUESTDB_BBO_TTL`) |
| `orderbooks` | `bids` and `asks` as `DOUBLE[][]` | HOUR, WAL; 1 HOURS |
| `perps_liquidity` | Spread, depth, slippage and book coverage | HOUR, WAL; 3 DAYS |
| `ingest_stats` | Worker/channel counters and lag | DAY, WAL; 30 DAYS |
| `orderbooks_1s` | One-second book snapshots (closed 5 s periods only) | HOUR materialized view, `REFRESH IMMEDIATE PERIOD` (5 s, ~6 s behind); 3 DAYS |
| `perps_liquidity_1m` | Liquidity aggregates | HOUR materialized view; 3 DAYS |
| `perps_trades_10s` | Price/volume/flow aggregates (closed 10 s buckets) | HOUR materialized view, `REFRESH IMMEDIATE PERIOD` (10 s + 2 s delay); 2 DAYS |
| `ingest_health` | Latest metric row per worker/channel | SQL view over `ingest_stats` |

The designated timestamp of `trades` is cryptofeed's receipt time; `orderbooks` and `bbo` are
stamped by QuestDB on arrival and keep the client receipt time in `receipt_timestamp`.
`exchange_timestamp` keeps venue time. Perps liquidity is computed from the in-memory book, not just the
stored depth. Existing tables can differ from these creation defaults: inspect
`SHOW CREATE TABLE` and `table_partitions()` before changing retention or schema.

Retention: everything without a shorter policy of its own keeps 3 days (`trades`, `orderbooks_1s`,
`perps_liquidity_1m`; `QUESTDB_RETENTION`, default `3 DAYS`); `init_questdb_tables.py` ALTERs a live table
only when its TTL differs (each ALTER ends the push subscriptions on it once). Shorter policies stay:
`orderbooks` 1 HOUR, `bbo` 1 DAY, the 10 s views 2 DAYS; `ingest_stats` keeps 30 DAYS.

Containers: every compose service restarts `unless-stopped` and rotates its Docker log (`json-file`, 3 x 50 MB).

## How Deephaven reads the data

The library files are in `data/deephaven/notebooks/lib/`. Their module names are
unchanged and that directory is added to Python's import path.

| Module / API | Data path and intended use |
|---|---|
| `qdb.get_trades`, `qdb.run_query` | Static Arrow results over QWP; optional PostgreSQL/ConnectorX fallback |
| `qdb_java.push_table` | Applied-WAL push on :9010 decoded into Java chunks; bounded ring by default |
| `qdb_push_table.push_table` | Python push into a Deephaven streaming table |
| `qdb_pubsub.create_pubsub_table` | Append-only in-memory push log exposed through TableDataService |
| `qdb_hybrid.create_hybrid_table` | History pages from QuestDB plus an in-memory pushed tail and late rows |
| `qdb_backend.create_live_table` | Polls a settled prefix of QuestDB storage and reads pages on demand |
| `qdb_feed.feed_table`, `feed_query` | Polling feeds/state tables, used by dashboards over materialized views |
| `qdb_apps.published` | Subscribe to a published app's table after portal authorization |

The Java gateway distinguishes snapshots, inserts, updates and upserts. Snapshot
windows, capacities and dedup behavior depend on the chosen API. The polling
backend counts and omits rows that arrive behind its settled watermark; use the
hybrid/push variants when those late rows must remain visible. An in-memory log
with no capacity is not bounded storage. Reconnect behavior has the limitations
listed under validation below.

Six scripts remain at the notebook root: `perps_dashboard.py`,
`ingest_dashboard.py`, `trades_live_java.py`,
`orderbooks_live_via_questdb_wal.py`, `trades_chart_live.py` and
`crossarb_dashboard.py`. Seven alternative scripts are in `examples/`
(including `portal_publish_demo.py`); fifteen support modules are in `lib/`. See the
[notebook guide](../data/deephaven/notebooks/README.txt).

## Base and tenant modes

The base Compose file starts QuestDB, cryptofeed and one anonymous Deephaven
server. The tenant overlay instead starts the portal and authentication services;
personal `dh-<user>` containers are created through the Docker API. The base
Deephaven service is placed behind the optional `shared-dh` profile.

| Endpoint | Base default | Tenant default |
|---|---|---|
| Deephaven IDE | `http://localhost:10000` | `http://<user>.dh.localhost:8000/ide/` |
| Portal | Not started | `http://dh.localhost:8000/` |
| QuestDB HTTP/QWP | Host port 9000 | Loopback port 9000, authenticated |
| QuestDB PG wire | Host port 8812 | Loopback port 8812, authenticated |
| QuestDB pubsub | Host port 9010 | Loopback port 9010, authenticated |
| TCP ILP | Host port 9009 | Disabled |
| Keycloak | Not started | `http://keycloak.dh.localhost:8000/` when bundled |
| MCP | Not started | `http://mcp.dh.localhost:8000/mcp` when enabled |

Tenant sign-in flows through Traefik, oauth2-proxy and OIDC. The portal verifies
proxy identity headers and enforces owner/admin access to personal servers. IdP
`qdb-*` groups become JWT grants checked by QuestDB. A JWT user named `admin` is
not a superuser unless the groups grant that role; configured basic-auth admin
credentials remain administrative. Grant edits are rechecked for live streams,
but an already-established stream can outlive token expiry; reconnect needs a
valid token. This is not immediate IdP-driven revocation of every data connection.

Published apps run as their owner in separate `app-<name>` containers with the
interactive console disabled. Viewers receive the app's output under the owner's
data grants. Viewer-list changes rotate the app key by stopping/redeploying it;
group changes and offboarding rotate other running apps' keys because recipient
keys are not tracked individually. This briefly interrupts apps. A failed
redeployment leaves the stopped app stopped. App revocation has focused unit
coverage, not a complete runtime security qualification.

Portal chat requires an Anthropic API key. MCP exposes the same notebook and
execution tools through its OAuth flow. These features have unit coverage;
a live external Claude session was not part of the recorded stack validation.
See [portal configuration and workflows](../docker/portal/README.md).

## Persistence and lifecycle

| State | Default location |
|---|---|
| QuestDB database | Bind mount `./data/questdb` |
| Base Deephaven notebooks/files | Bind mount `./data/deephaven` |
| Ingest retry spool | Named volume `cryptofeed-spool` |
| Personal notebooks/files | Named volume `dhdata-<user>` |
| Shared scripts in personal servers | Repository notebook directory mounted read-only at `notebooks/shared` |
| Portal state, app versions and OAuth state | Portal data volume mounted at `/var/lib/portal` |
| Keycloak database | Its PostgreSQL named volume |
| Optional development cold bucket | Named volume `cold-s3` |

Notebook files persist across server recreation; live Python variables and ticking
tables do not. `make down` and `make tenants-down` discover all Compose deployments created
from this checkout, stop their portal sweepers, remove personal/app containers
on their Compose-owned networks, and run each original Compose invocation with
`down`. Volumes are retained; other checkouts are excluded. Preview the commands
with `python3 -B scripts/stack_down.py --dry-run`.
`make rebuild` and any `down -v` remove Compose named volumes, so use `build` then
`up -d` for routine upgrades. Database bind mounts are not deleted by `down -v`.

## Storage policies and cold storage

The default custom QuestDB build supports `TO PARQUET`; cold storage is opt-in
through `docker-compose.cold.yml` / `make cold-up`. It adds an rclone/FUSE mount,
the tier agent and a local S3-compatible development service. Linux FUSE access,
`/dev/fuse`, and the overlay's container capabilities are required.

```sql
ALTER TABLE trades SET STORAGE POLICY(
    TO PARQUET 1 DAY, TO REMOTE 7 DAYS, DROP REMOTE 1 YEAR
);
SELECT * FROM storage_policies();
SELECT tier_status();
```

Do not use remote stages without enabling the tier. `DROP REMOTE` must first
upload/adopt an expired local partition; it is not local TTL. The tier verifies
remote data before removing local copies, coordinates ownership and object
cleanup, and rehydrates partitions for late writes. It does not replicate the
live ingest stream between independent QuestDB nodes. The bundled S3 server is a
development stand-in, not a separate durable backup service. Follow the
[storage-policy](../docker/questdb/STORAGE_POLICY.md) and
[cold-storage](../docker/questdb/COLD_STORAGE.md) guides for operational details.

## Current base stack

The base stack is the Compose project of this checkout: `make build && make up` starts
`questdb`, `cryptofeed` and `deephaven` on network `quest_ntw`; check it with `make ps`
and `make test`. Tenant mode is `make tenants-up` (portal, Traefik, oauth2-proxy,
optional Keycloak) and `make cold-up` adds the cold-storage overlay. `make down`
discovers every Compose project created from this checkout (preview:
`python3 -B scripts/stack_down.py --dry-run`). Check live container status before
relying on any snapshot in this document.

### Historical note (2026-10-26): isolated review deployment

The October review used two isolated projects, `dq-review` (base stack, data under
`/tmp/dq-review/data/questdb`) and `dq-tenant-review` (tenant stack, data under
`/tmp/dq-review/tenant-data`, secrets in `/tmp/dq-review/tenants.env`). They used
different QuestDB databases and temporary override files in `/tmp`. That directory
and those projects no longer exist; the commands that targeted them are not kept.

## Validation and remaining work

Recorded October 26, 2026 (QuestDB 10.1.0, Deephaven 42.7):

| Recorded check (2026-10-26) | Result |
|---|---|
| QuestDB, Deephaven, cryptofeed, portal builds | Passed |
| Host Python suite after consolidation | 213 passed, 5 cryptofeed-dependent skips |
| Cryptofeed suite inside its image, before path-only consolidation | 206 passed, no skips |
| ACL and expired-partition data-loss regressions | 4 passed |
| Storage-policy checks with accelerated test intervals | 31/31 passed |
| Pubsub/hybrid run | Exact final values for 65,258 rows; no missing/null/moved positions; no reconnect |
| Cold-storage functional suite | 61 checks passed, including recovery and bootstrap |
| Cold-storage stress | 3,263 inserts, 1,087 late writes; both nodes ended with 28,343 identical rows |
| Fresh-server smoke after consolidation | Static, Java/Python push, hybrid and both dashboards passed |
| Browser SSO on Deephaven 42.7 (2026-10-26) | Own-server access, cross-user denial, admin access, no-group denial and logout passed |

Reproduce the base checks with `make test` and `make pytest`; run portal unit tests
with `python -m unittest discover -s docker/portal/test`. The storage-policy harness is
`docker/questdb/questdb-patches/test/storage_policy.sh`; it requires the short
check/retry intervals documented in its header. The opt-in ACL/cold regressions
in `tests/stack/test_runtime.py` need dedicated configured endpoints. Cold-tier
failure/recovery tests are under `docker/questdb/plugin/test/tier/` and must use
disposable data. These harnesses are not read-only production health checks.

Open issues include snapshot/live overlap under repeated concurrent apply,
dedup-index seeding races, and timestamp-based reconnect windows that cannot
recover arbitrarily late rows. Worker failure isolation, initializer error
propagation, portal origin/metadata-fetch hardening and hostname collisions need
further review. App key rotation and external Claude/MCP need fuller runtime
coverage. Live venue data was observed, but every venue/instrument was not audited.

The [review report](review-2026-10-26/report.txt),
[consolidation report](review-2026-10-26/consolidation.txt) retain
the evidence and limitations. Historical timing numbers elsewhere are not fresh
benchmarks or throughput guarantees.

## IDE publishing and portal relocation (2026-10-26)

Portal code, configuration, frontend, and tests now live in `docker/portal/`.
Compose, setup scripts, Make targets, and active documentation use that location.
The portal image serves a version-pinned Deephaven UI patch with a top-right
Publish button on rendered dashboard tabs. Save and Run the source notebook,
select its dashboard tab, then Publish → Run preview → Publish version. Full
notebook execution records source provenance so notebook and app name can be
filled automatically. Preview runs in a separate private app server; promotion
uses the exact previewed source and briefly restarts the published app.

Validation: 27 Python tests, 8 frontend browser tests, frontend production build,
and patched upstream TypeScript checks passed. The live native IDE flow opened
`portal_publish_demo.py` from File Explorer, ran it, automatically selected the
existing app, rendered the fresh preview, and published `synthetic-market-demo`
version 4. Personal workspaces were not restarted. See
[patch and live-test instructions](../docker/portal/ide-patch/README.md).
The published v4 server is healthy. Browser inspection verified two charts, each
with three 120-point series; Alice can view the shared app, Alice receives 403
for Ops's IDE, and an administrator opening Alice's IDE cannot publish from it.

## 2026-12-05: QuestDB 10.2.0 / Deephaven 43.1

Upgrade of the custom builds (`f3c4070`, `aeace01`, `a85ca51`, `cd59b97`, `5ad74dc`) with
these recorded results:

- **Plugins:** both Java plugins compile unchanged against QuestDB 10.2.0 and Deephaven 43.1
  (`javac --release 25`, Java client 1.3.12). `SecurityContext.java` and `cairo/security/`
  are unchanged, so `AclSecurityContext` needs no new override. The `/docker-entrypoint.sh` JVM
  flags equal 10.1.0's.
- **Storage-policy patch:** rebased onto 10.2.0. WAL-table Parquet conversion now goes through
  QuestDB's compaction job (`tryRequestParquetConversion`). All 31 checks of
  `questdb-patches/test/storage_policy.sh` pass on the `questdb-pubsub:10.2.0-test` image.
- **Cold storage:** `plugin/test/tier/e2e.py` ALL PASSED (302 s); `stress.py` passed
  (2,284 inserts, 761 late into old partitions, 27,364 rows exact on both nodes).
- **Pub/sub fixes found on the way:** `SNAPSHOT <n>s|m|h|d` streamed the whole table because
  SQL `now()` is epoch 0 in the plugin's context (bound now from the engine clock); one
  `WalReader` per WAL directory (the shared reader fell behind and QuestDB purged the segment).
  Checked by `test/pubsub_checks.py`, `test/hub_multiwal.py`, `test/acl_checks.py`.
- **Deephaven plugin:** stall watchdog, 1-8 s backoff, loud failure logging; `test/resume.py`
  (ALTER mid-stream, exact rows). 43.1 vs 42.7 at 300 rows/s, seen in Deephaven p50 / p99:
  58 / 108 ms vs 59 / 109 ms (100 ms flush), 10.4 / 31 ms vs 10.7 / 32 ms (10 ms flush).
- **Python client 6.1.0:** no code change. The IDE publish patch applies to web-client-ui
  v1.34.2 unchanged (offsets only); `npm run types` passes.
- **Latency tuning (`80052fa`):** 50 ms client flush and spot books, Barrage minimum update
  interval 100 ms. `init_questdb_tables.py` only ALTERs when state differs, because every ALTER
  ends all push subscriptions.
- **New:** cross-exchange arbitrage dashboard (`crossarb_dashboard.py`).
- **Timestamps (one writer clock):** the shared writer stamps `trades`, `orderbooks`, `bbo` and
  `perps_liquidity` from one strictly increasing clock; `receipt_timestamp` is cryptofeed's
  receipt time on all four. Hard kills of the writer, the container or QuestDB end with no
  duplicate and no lost acknowledged row (DEDUP on all four tables + resend guards seeded after
  the spool is confirmed; CLAUDE.md, "Books writer"). Measurements (out-of-order rows, write amp, commits/s, CPU, latency) are in CLAUDE.md,
  gotcha "One writer clock ...", and nowhere else. The earlier server-stamp A/B (orderbooks write amp
  3,184 / 24,320 -> 1.0) is history there too.
- **Cleanup:** `quotes` / `quotes_1s` dropped (spot top of book is in `bbo`); QuestDB usage
  telemetry off (`QDB_TELEMETRY_ENABLED=false`; the local `sys.telemetry_wal` table remains); log
  rotation and `restart: unless-stopped` on all services; ACL admin gates need the `admin` grant;
  pub/sub snapshots are one pinned scan (a live subscriber's max gap during a ~235k-row snapshot
  0.24-0.46 s, was 0.97-1.41 s); `qdb-deephaven` `blink` shares one subscription per key.
- **Tests:** `make pytest` 239 passed, 5 skipped; portal unit tests 37. The tenant stack is not
  deployed on the development host (its containers and volumes were removed).

The October 26 results above (10.1.0 / 42.7) were not re-run in full; this entry lists
only what was re-run on 2026-12-05.
