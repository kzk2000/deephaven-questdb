#!/bin/bash
# Phase-2 driver of the disposable end-to-end stack (project `e2e`, ports 39000/39009/39010/39812/39100).
# NEVER touches the live containers. Steps run one at a time, each waits until the 1-min load is < LOAD_MAX.
#   docker/e2e/run.sh <step>...     steps: prepare build up plugin notebooks exact health backup resilience switch speed down all
# Env: E2E_DIR (/tmp/e2e) LOAD_MAX (10) RES (results dir, $E2E_DIR/res) E2E_COMPOSE_EXTRA (one more compose file,
#   e.g. other image tags; resilience.sh / switch.sh read it too)
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1
E2E_DIR=${E2E_DIR:-/tmp/e2e}; LOAD_MAX=${LOAD_MAX:-10}; RES=${RES:-$E2E_DIR/res}; export E2E_DIR
DC=(docker compose -p e2e -f docker-compose.yml -f docker/e2e/docker-compose.e2e.yml ${E2E_COMPOSE_EXTRA:+-f "$E2E_COMPOSE_EXTRA"})
Q=http://127.0.0.1:39000; PS=127.0.0.1:39010; mkdir -p "$RES"
PY=(uv run --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 --with PyYAML==6.0.5 --with pandas python)
PYDH=(uv run --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 --with pandas --with pydeephaven==43.1.0 python)
gate() { while [ "$(awk '{print int($1)}' /proc/loadavg)" -ge "$LOAD_MAX" ]; do echo "load high, waiting"; sleep 30; done; }
run() { n=$1; shift; gate; echo "== $n"; nice -n 15 "$@" > "$RES/$n.log" 2>&1; rc=$?; echo "$n rc=$rc" | tee -a "$RES/summary"; }
q() { curl -sG "$Q/exec" --data-urlencode "query=$1"; }

prepare() {  # copies of everything the stack would write to
  mkdir -p "$E2E_DIR/data/questdb" "$E2E_DIR/data"; rm -rf "$E2E_DIR/data/deephaven"
  cp -R data/deephaven "$E2E_DIR/data/deephaven"
}
build() {  # ~10-15 min, 3 cores: deephaven pip + plugin, questdb jar only. The ingest image is never built here: an e2e
  # build would tag the live questdb-ingest:latest, so rust-ingest:dev must exist already or E2E_INGEST_IMAGE names another
  img=${E2E_INGEST_IMAGE:-rust-ingest:dev}
  docker image inspect "$img" >/dev/null 2>&1 || { echo "ingest image $img not found: docker build -t $img docker/ingest"; return 1; }
  gate; nice -n 15 "${DC[@]}" build questdb deephaven
}
up() { "${DC[@]}" up -d; for _ in $(seq 60); do grep -q dataset <<<"$(q "select 1")" && break; sleep 5; done; sleep 60; }
down() { "${DC[@]}" down -v; }

plugin() {  # every plugin / script test, against the e2e QuestDB (QDB_HTTP / QDB_PUBSUB: never :9000)
  export QDB_HIST_CAP=1000000 QDB_HTTP=$Q QDB_PUBSUB=$PS QDB_CONTAINER=e2e-questdb QUESTDB_TEST_HOST=127.0.0.1 QUESTDB_TEST_PORT=39000
  T=docker/questdb/plugin/test
  run ingest_integration bash docker/e2e/ingest_integration.sh   # stops the e2e ingest meanwhile
  run pubsub_checks "${PY[@]}" $T/pubsub_checks.py
  run hub_multiwal "${PY[@]}" $T/hub_multiwal.py 20 8 100        # needs QDB_ILP_PORT=39009
  run snapshot_race "${PY[@]}" $T/snapshot_race.py 300000
  run snapshot_limit "${PY[@]}" $T/snapshot_limit.py             # 3M rows, ~3 min; IDLE_MILLIS=5000 is set by up() env below
  run storage_policy env QDB_URL=$Q bash docker/questdb/questdb-patches/test/storage_policy.sh   # needs STORAGE_POLICY_CHECK_INTERVAL=5000 (e2e env)
  run dh_resume env DH_PORT=39100 "${PYDH[@]}" docker/deephaven/plugin/test/resume.py     # DH :39100, see its docstring env
  # separate disposable servers (own ports, not the e2e project): ACL (acl_checks.py header recipe on 39600/39610)
  #   and cold tier (tier/build-runtime.sh, tier/e2e.py, tier/stress.py: 3 nodes + rclone S3, ~10 min, ~4 cores)
  run acl_checks env QDB_IMAGE="${QDB_IMAGE:-e2e-questdb:final}" bash docker/e2e/acl.sh
  run tier_e2e bash -c 'cd docker/questdb/plugin/test/tier && ./build-runtime.sh && python3 e2e.py'
  run tds_core bash docker/deephaven/plugin/tds/test.sh           # integration branch / after java-tds merge only
  run unit_misc bash -c 'python3 -m unittest discover -s tests/ops; python3 -m unittest discover -s docker/portal/test'
}
notebooks() { run notebooks "${PYDH[@]}" docker/e2e/run_notebooks.py --port 39100; }
exact() {  # Java TDS + push tables vs QuestDB over a closed window (probe tables in the e2e Deephaven)
  run exact_probe "${PYDH[@]}" docker/e2e/smooth_probe.py start
  sleep 600
  run exact "${PYDH[@]}" docker/e2e/smooth_exact.py --port 39100 --qdb "$Q" --minutes 8
  run exact_report "${PYDH[@]}" docker/e2e/smooth_probe.py report
}
health() { run health "${PY[@]}" scripts/health_check.py --url $Q --pubsub; }  # also --set to check freshness fails when the ingest is stopped
backup() {  # CHECKPOINT backup of the e2e data dir, then scripts/restore_drill.sh (own ports 39000 -> set DRILL_PORT_BASE=39200)
  run backup bash -c "q() { curl -sG $Q/exec --data-urlencode \"query=\$1\"; }; q 'CHECKPOINT CREATE' >/dev/null; docker run --rm -v $E2E_DIR/data/questdb:/q:ro -v $E2E_DIR:/out alpine:3 tar -C /q -cf /out/backup.tar . ; q 'CHECKPOINT RELEASE'"
  run restore_drill env DRILL_PORT_BASE=39200 QDB_IMAGE=${QDB_IMAGE:-e2e-questdb:final} scripts/restore_drill.sh "$E2E_DIR/backup.tar"
}
resilience() { run resilience bash docker/e2e/resilience.sh; }  # kill the ingest, restart / kill questdb: counts, no duplicate trades
switch() { run switch bash docker/e2e/switch.sh; }              # INGEST_ORDERBOOKS=0 then back to 1, end to end
speed() { run speed bash docker/e2e/crossarb_speed.sh; }       # see README.md "Crossarb speed"
all() { prepare; build; up; plugin; notebooks; exact; health; backup; resilience; switch; speed; down; }
for s in "$@"; do "$s"; done
