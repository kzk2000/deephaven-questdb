# Disposable end-to-end stack

A second copy of the base stack as its own Compose project (`-p e2e`): other container names, image tags, network
(100.223.77.0/24), data directories (`E2E_DIR`, default `/tmp/e2e`) and ports, all on `127.0.0.1`. It runs real
ingest from the venues and is where everything that writes, kills or restarts is tested. Nothing here references
the live containers, and the scripts that take a port refuse the live ones.

| Service | Container | Host ports | Caps |
|---|---|---|---|
| QuestDB | `e2e-questdb` | 39000 (HTTP / QWP), 39009 (ILP), 39010 (pub/sub), 39812 (Postgres wire) | 2 CPUs, 4 GB |
| Deephaven | `e2e-deephaven` | 39100 | 2 CPUs, 6 GB (`-Xmx4g`) |
| ingest | `e2e-ingest` | | 1.5 CPUs, 1 GB |

The ingest image is not built by this project: `E2E_INGEST_IMAGE` (default `rust-ingest:dev`, the tag of test builds: `docker build -t rust-ingest:dev docker/ingest`)
must exist; the project never builds it and never uses the live `questdb-ingest:latest` unless you name it. It reads the same `config/` as the live stack (`E2E_CONFIG`
selects another folder).

`Dockerfile.questdb` takes the patched QuestDB runtime from the already built `questdb-pubsub` image and adds the
plugin jar compiled from this checkout, so it needs no QuestDB source build. The restore drill uses the same
default ports: run it with `DRILL_PORT_BASE=39200` while this stack is up.

## Running

```bash
docker/e2e/run.sh prepare build up      # copy data/deephaven, build the QuestDB and Deephaven images, start, warm up
docker/e2e/run.sh plugin notebooks      # any of the steps below, in any order
docker/e2e/run.sh down                  # removes the project and its volumes
docker/e2e/run.sh all                   # everything, in sequence: several hours
```

Each step waits until the 1-minute load is below `LOAD_MAX` (10), runs at `nice 15` and writes
`$E2E_DIR/res/<step>.log` plus one line in `$E2E_DIR/res/summary`. `E2E_COMPOSE_EXTRA=<file>` adds one more
compose file (for example other image tags) to every command.

| Step | What it runs |
|---|---|
| `plugin` | `ingest_integration.sh` (`docker/ingest/tests/integration.py`: kill -9 of the writer, QuestDB stop / kill, rejection and recovery; stops the e2e ingest meanwhile, builds the probe in a capped container), `pubsub_checks.py`, `hub_multiwal.py`, `snapshot_race.py`, `snapshot_limit.py`, `storage_policy.sh`, the Deephaven plugin's `resume.py`, `acl.sh` (its own ACL QuestDB on 39600 / 39610), the cold-tier `e2e.py`, the TDS core tests, the ops and portal unit tests |
| `notebooks` | `run_notebooks.py`: every notebook and example runs without an exception, its tables tick, the server log stays clean |
| `exact` | `smooth_probe.py` + `smooth_exact.py`: Java TDS and push tables against QuestDB over a closed window |
| `health` | `scripts/health_check.py` against the stack |
| `backup` | a checkpoint backup of the e2e data directory, then the restore drill |
| `resilience` | `resilience.sh`: SIGKILL of the ingest container, QuestDB restart and kill, graceful stop; checks no duplicate keys and no lost acknowledged row (`idgaps.py`: trade-id continuity) |
| `switch` | `switch.sh`: `INGEST_ORDERBOOKS=0` and back, health and dashboards in both states |
| `speed` | `crossarb_speed.sh`: how fast a quote reaches the crossarb board (below) |

Run by hand, not part of `all`:

- `latency_stack.sh` + `latency_run.sh <label>` + `latency_report.py`: end-to-end latency and CPU of one ingest
  build from a fresh stack (receipt → readable in QuestDB with `latency_visible.py`, receipt → Deephaven listener
  with `smooth_probe.py`), so that builds can be compared. The service is always `ingest` / `e2e-ingest`: the Rust
  image is the default, the previous Python image runs with `E2E_COMPOSE_EXTRA=docker/e2e/baseline-cryptofeed.yml`
  (its header says which image and feeds file to name), and both are measured by the same scripts.
- `hardening_checks.py` (pub/sub: dropped table, handshake caps, token expiry), `retype_check.py` (a push table
  whose QuestDB table is recreated with a retyped column stops with one error), `snapshot_race.py`.
- `crossarb_tile_latency.py`: quote receipt → KPI tile in a browser; read-only, so it may also point at a
  running base stack.

Not covered: the tenant stack (`docker/portal/test/e2e_sso.py`, `spoof_checks.sh` need `make tenants-up`).

## Crossarb speed: the hops

`crossarb_speed.sh [seconds]` loads `probe/server_probe.py` into the e2e Deephaven only, `probe/browser.py kpi`
watches the "Best live net edge" tile with Playwright, and `probe/analyze.py` prints the table. All stamps are on
the host clock; the browser's offset is measured first (200 round trips, minimum RTT / 2) and subtracted.

1. venue `exchange_timestamp` → `receipt_timestamp` (informational: venue clocks differ)
2. `receipt_timestamp` → writer `timestamp` → commit visible in QuestDB
3. commit → push batch received by the Deephaven plugin
4. push batch → the crossarb engine emits the edge / episode row
5. engine row → rendered in the browser

Results: [docs/performance.md](../../docs/performance.md).
