# Phase 2: disposable end-to-end stack (plan)

Everything runs as compose project `e2e` (`docker/e2e/run.sh`), never the live stack. Built from the branch
`test/integration` (octopus of ops/health-switch-cpu-limits, portal/security, questdb-plugin/hardening; java-tds and
notebooks/bounded-state join once ready). Files here: `docker-compose.e2e.yml` (names, tags, ports 39000/39009/39010/39812/39100,
own subnet 100.223.77.0/24, caps questdb 3 cpus, deephaven 3 / 6g (-Xmx4g), cryptofeed 2 / 3g, workers 2), `Dockerfile.questdb`
(live patched runtime + plugin jar from this checkout; no 10 min source build), `run.sh` (steps, load gate < 10 before each step,
sequential), `run_notebooks.py`, `resilience.sh`, `switch.sh`, `acl.sh`; `smooth_probe.py` + `smooth_exact.py` (Java TDS exactness), `probe/`, `crossarb_speed.sh`.
Port 39000/39010/39812 equal the restore drill's defaults: the drill is run with DRILL_PORT_BASE=39200.

| step | what | wall | cores (peak) |
|---|---|---|---|
| build | 3 images (deephaven pip+plugin, cryptofeed pip, questdb jar) | 10-15 min | 3 |
| up + warm-up | real ingest all venues, orderbooks ON | 5 min | ~8 caps, typically 4-5 |
| plugin | pytest integration+simulation, pubsub_checks, e2e_live, hub_multiwal, snapshot_race/limit, storage_policy, dh resume, acl, cold tier e2e, tds core | 45-60 min | 4-6 (tier: 4) |
| notebooks | every notebook + example, ticking, log scan | 10 min | 4 |
| exact | Java TDS + push tables vs QuestDB, 10 min + closed-window diff | 20 min | 4 |
| health | against the stack, plus a stop-cryptofeed negative case | 5 min | <1 |
| backup | CHECKPOINT tar (hold seconds only) + restore drill | 10 min | 2 |
| resilience | SIGKILL books writer / cryptofeed, questdb restart, graceful stop: no loss, 0 duplicate trades | 15 min | 5 |
| switch | INGEST_ORDERBOOKS=0, back to 1 | 10 min | 5 |
| speed | crossarb speed (below), 3 configs x 20 min | 75 min | 6 |
Total about 3.5-4 h wall, 8 cores cap (never more than the caps), steps sequential, `nice -n 15`.

Not covered by e2e even then: tenants stack / IdP (portal e2e_sso.py, spoof_checks.sh need Keycloak + Traefik + Chromium, a separate
~30 min run on the portal/security branch with `make tenants-up`), upgrade/questdb-10.3.0.

## crossarb speed: how fast does an opportunity reach the dashboard
Runs on the e2e stack because live orderbooks ingest is off (all 5 perp venues, orderbooks ON). Hops, one host clock
(`time.time_ns()`; browser stamps `performance.timeOrigin + performance.now()`; the offset browser vs host is measured first
(page posts its clock to a local endpoint, 200 round trips, min-RTT/2) and subtracted):
1. venue `exchange_timestamp` -> `receipt_timestamp` (venue + network, informational: venue clocks skew)
2. `receipt_timestamp` -> QuestDB designated `timestamp` (client flush + network; orderbooks/bbo are server-stamped) and commit visible
3. commit -> push batch received by the Deephaven plugin listener (`QuestDb` subscription, probe listener in the e2e server only)
4. listener -> crossarb engine emits the edge / episode row (`ca_*` tables; probe: Python table listener adds `engine_ns`)
5. engine row -> rendered in the browser (Playwright on `http://localhost:39100/iframe/widget/?name=crossarb_dashboard`,
   MutationObserver on the row/cell of a new episode id or changed edge value, compared with the row's server stamp)
Per opportunity/episode and per quote update, report n, p50/p90/p99/max for each hop and end to end (receipt -> engine row,
receipt -> browser) and which hop dominates. Probe code lives only in `docker/e2e/probe/` and is loaded into the e2e server
(mounted copy of the notebook, never `/data/storage/notebooks` of the live stack). Configs: (A) master ingest with
`-Dbarrage.minUpdateInterval=100`, (B) the same with 25 (cheap: env change + recreate deephaven), (C) the trades-writer branch's
ingest (writer stamps, adaptive flush) if ready, since hop 2 depends on it. 20 min each, >= several hundred episodes expected on
5 venues; if too few, lower the crossarb threshold in the e2e session only.
