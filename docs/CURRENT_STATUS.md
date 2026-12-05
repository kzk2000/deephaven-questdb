# Current stack: architecture and operations

Documentation snapshot: **October 26, 2026**. Source configuration defines defaults;
the review logs record what was tested. Neither is a continuous health guarantee.

## Components and versions

| Component | Version / image | Role |
|---|---|---|
| QuestDB | `questdb-pubsub:10.1.0` | Custom source build plus storage-policy patch and pubsub/ACL/tier plugin |
| Deephaven | `deephaven-qdb:43.1` | `ghcr.io/deephaven/server-ui:43.1` plus the Java push plugin and notebook dependencies |
| Ingest | cryptofeed 3.0.1; Python 3.13.16 | Supervised market-data workers |
| Python QuestDB SDK | 5.0.0 | Ingest and Arrow query client |
| Java QuestDB client | 1.3.9 | Deephaven plugin QWP client |
| Portal | repository Python service; pydeephaven 43.1.0 | User/container lifecycle, notebook tools, apps, chat/MCP |
| Traefik | `traefik:v3.6` | Browser routing and forward-auth chain |
| oauth2-proxy | `v7.12.0` | OIDC browser sessions |
| Keycloak / PostgreSQL | Keycloak 26.4 / PostgreSQL 17 | Optional bundled identity provider and its database |
| Cold-store development service | rclone 1.71.1 | Optional local S3-compatible endpoint |

Dockerfiles and dependency constraints are the authoritative version pins. The
portal pins bitstring 4.3.1 to retain the constructor used by pydeephaven. Both Java
plugins compile against the runtime used by their final image. A QuestDB version
change also requires rebasing `questdb-patches/0001-storage-policies.patch`.

## Ingestion and storage

`feeds.yaml` is read at worker startup. The supervisor initializes tables, builds
a shard plan and starts worker processes plus the separate perps process. The
checked-in spot feeds cover Coinbase, Kraken and Bitstamp; the perps process covers
Deribit, OKX, Hyperliquid, Bybit and Binance USDT-M. Actual availability depends on
venue connectivity and configured symbols. Coinbase uses the repository's public
Exchange WebSocket adapter.

Trades and quotes are written through the QuestDB SDK. The default configuration
uses QWP on port 9000 with a **100 ms flush interval**. `QUESTDB_PROTOCOL=http`
selects ILP/HTTP. Unacknowledged rows use the `cryptofeed-spool` volume. Quotes skip
unchanged values; spot book snapshots default to 20 levels and a 100 ms conflation
interval. Worker metrics are emitted every 10 seconds. See the
[ingestion guide](../docker/cryptofeed/INGEST.md) for controls and scaling.

Schema creation lives in `docker/cryptofeed/src/init_questdb_tables.py`:

| Object | Contents | Partition / retention defaults |
|---|---|---|
| `trades` | Spot/perps trades, normalized size and notional | HOUR, WAL; no TTL; dedup on timestamp/exchange/symbol/trade_id |
| `quotes` | Bid/ask prices and sizes | HOUR, WAL; 3 DAYS, configurable with `QUESTDB_QUOTES_TTL` |
| `orderbooks` | `bids` and `asks` as `DOUBLE[][]` | HOUR, WAL; 1 HOURS |
| `perps_liquidity` | Spread, depth, slippage and book coverage | HOUR, WAL; 3 DAYS |
| `ingest_stats` | Worker/channel counters and lag | DAY, WAL; 30 DAYS |
| `orderbooks_1s` | One-second book snapshots | HOUR materialized view; no TTL |
| `quotes_1s` | One-second quotes | HOUR materialized view; same TTL setting as quotes |
| `perps_liquidity_1m` | Liquidity aggregates | Materialized view |
| `perps_trades_10s`, `spot_trades_10s` | Price/volume/flow aggregates | HOUR materialized views; 2 DAYS |
| `ingest_health` | Latest metric row per worker/channel | SQL view over `ingest_stats` |

The designated market-data timestamp is receipt time; `exchange_timestamp` keeps
venue time. Perps liquidity is computed from the in-memory book, not just the
stored depth. Existing tables can differ from these creation defaults: inspect
`SHOW CREATE TABLE` and `table_partitions()` before changing retention or schema.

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

Five scripts remain at the notebook root: `perps_dashboard.py`,
`ingest_dashboard.py`, `trades_live_java.py`,
`orderbooks_live_via_questdb_wal.py` and `trades_chart_live.py`. Six alternative
scripts are in `examples/`; fourteen support modules are in `lib/`. See the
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

## Current local deployment

The review session intentionally used isolated projects and data. The base review stack and tenant stack use **different QuestDB databases**.
Both were stopped while validating the repaired `make down` command; their data
volumes remain. The later Data Workspace preview validation restarted the tenant
portal, QuestDB, Traefik, OAuth proxy, and Keycloak/PostgreSQL, plus Alice's personal
workspace. The base review stack and ingestion were not restarted. The portal is
at `http://dh.localhost:8000/`; its new overview is at
`http://dh.localhost:8000/preview/`. Check live container status before relying on
this snapshot.

| Project | Containers / endpoints | Database data |
|---|---|---|
| `dq-review` | `dq-review-*`; Deephaven :10000, QuestDB :9000/:8812/:9010 | `/tmp/dq-review/data/questdb` |
| `dq-tenant-review` | `dq-tenant-*`; portal :8000, QuestDB loopback :39000/:39010 | `/tmp/dq-review/tenant-data` |

The tenant test credentials are session-specific; they are not defaults for a
new installation. Secrets are in `/tmp/dq-review/tenants.env` and are not committed.
This directory also holds override files. Run these from the repository root:

```bash
# Base review stack status (use the same prefix with logs/up/down).
docker compose -p dq-review \
  -f docker-compose.yml -f /tmp/dq-review/compose.yml ps

# Tenant review stack status.
docker compose --env-file /tmp/dq-review/tenants.env -p dq-tenant-review \
  -f docker-compose.yml -f docker-compose.tenants.yml \
  -f /tmp/dq-review/tenants.yml ps
```

Use the matching project/overrides when operating these services. `make down` now discovers and stops both review projects. Other default Make
commands, including `make up`, target the normal deployment; use the matching
project/override arguments with `up -d` to restart these review services. `/tmp` data and
configuration are temporary: preserve/migrate them deliberately before treating
this machine as a durable deployment. Cold-storage, ACL-probe and app-probe test
containers were removed after testing; cold storage is not currently enabled in
these two review stacks.

## Validation and remaining work

| Recorded check | Result |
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
| Browser SSO on Deephaven 42.7 | Own-server access, cross-user denial, admin access, no-group denial and logout passed |

Reproduce the base checks with `make test` and `make pytest`; run portal unit tests
with `python3 docker/portal/test/test_claude.py`. The storage-policy harness is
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
[consolidation report](review-2026-10-26/consolidation.txt), and adjacent logs retain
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
