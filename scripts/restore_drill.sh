#!/usr/bin/env bash
# Restore drill: unpack a `make backup` tar into a THROWAWAY QuestDB (own container, own ports,
# own data dir), check it recovers and answers, then remove everything. Never touches the live
# stack. Same steps as `make restore` (untar as root, touch _restore, start), via `docker run`.
#   scripts/restore_drill.sh backups/questdb-<ts>.tar[.gz]
# The throwaway server is published on 127.0.0.1 only. Env: DRILL_DIR (default /tmp/qdb-restore-drill), DRILL_NAME (qdb-restore-drill),
#      DRILL_PORT_BASE (39000: http=+0, pg=+812, pubsub=+10), QDB_IMAGE (questdb-pubsub:10.3.0),
#      DRILL_KEEP=1 keeps container + data dir, DRILL_TRIES (180) = how many 2 s waits for the server to answer.
set -euo pipefail
BACKUP=${1:?usage: restore_drill.sh backups/questdb-<ts>.tar[.gz]}
test -f "$BACKUP" || { echo "no such file: $BACKUP"; exit 2; }
DIR=${DRILL_DIR:-/tmp/qdb-restore-drill}; NAME=${DRILL_NAME:-qdb-restore-drill}
B=${DRILL_PORT_BASE:-39000}; IMG=${QDB_IMAGE:-questdb-pubsub:10.3.0}
case "$BACKUP" in *.gz) unpack="gzip -dc";; *) unpack="cat";; esac
cleanup() {
  if [ "${DRILL_KEEP:-0}" != 1 ]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker run --rm -v "$DIR":/d --entrypoint sh "$IMG" -c 'rm -rf /d/* /d/.[!.]*' >/dev/null 2>&1 || true
    rmdir "$DIR" 2>/dev/null || true
  fi
}
trap cleanup EXIT
t0=$(date +%s)
mkdir -p "$DIR"
$unpack "$BACKUP" | docker run --rm -i --user 0 -v "$DIR":/var/lib/questdb --entrypoint sh "$IMG" -c \
  'set -e; tar -xf - -C /var/lib/questdb; touch /var/lib/questdb/_restore'
echo "unpacked in $(( $(date +%s) - t0 )) s"
docker run -d --name "$NAME" -v "$DIR":/var/lib/questdb \
  -p 127.0.0.1:$B:9000 -p 127.0.0.1:$((B+10)):9010 -p 127.0.0.1:$((B+812)):8812 \
  -e QDB_CAIRO_WRITER_DATA_APPEND_PAGE_SIZE=1M -e QDB_SHARED_NETWORK_WORKER_COUNT=2 \
  -e QDB_SHARED_WRITE_WORKER_COUNT=4 -e QDB_SHARED_QUERY_WORKER_COUNT=4 \
  -e QDB_WAL_APPLY_WORKER_COUNT=2 -e QDB_MAT_VIEW_REFRESH_WORKER_COUNT=1 \
  -e QDB_TELEMETRY_ENABLED=false -e QDB_TELEMETRY_DISABLE_COMPLETELY=true \
  -e QDB_LOG_SQL_QUERY_PROGRESS_EXE=false -e QDB_LOG_W_STDOUT_LEVEL=ERROR \
  "$IMG" >/dev/null
answered=0
for _ in $(seq 1 "${DRILL_TRIES:-180}"); do
  if curl -fsS -G "127.0.0.1:$B/exec" --data-urlencode "query=select 1" >/dev/null 2>&1; then answered=1; break; fi
  [ "$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null)" = true ] || break # the container died: no point waiting
  sleep 2
done
if [ "$answered" != 1 ]; then
  echo "FAILED: the restored QuestDB did not answer on 127.0.0.1:$B (waited for up to ${DRILL_TRIES:-180} tries of 2 s) (container $NAME)" >&2
  docker logs --tail 20 "$NAME" >&2 2>&1 || true
  exit 1
fi
echo "server answering after $(( $(date +%s) - t0 )) s (total since start of drill)"
export Q_HTTP="127.0.0.1:$B" Q_PUBSUB="127.0.0.1:$((B+10))"
rc=0
python3 -I - <<'PY' || rc=1
import json, os, urllib.parse, urllib.request, sys
H = os.environ["Q_HTTP"]
def q(sql):
    u = f"http://{H}/exec?" + urllib.parse.urlencode({"query": sql})
    return json.load(urllib.request.urlopen(u, timeout=300))
bad = 0
t = q("select table_name, designatedTimestamp, partitionBy, ttlValue, ttlUnit, dedup, walEnabled, "
      "table_type from tables() order by 1")
print("tables():")
for r in t["dataset"]: print("  ", r)
# a view still catching up after the start reports 'refreshing' (seen on 10.3.0 for orderbooks_1s ~10 s in):
# wait up to 60 s for every view to settle, then judge
import time
for _ in range(60):
    mv = q("select view_name, view_status, refresh_type, base_table_name from materialized_views() order by 1")
    if all(r[1] != "refreshing" for r in mv["dataset"]): break
    time.sleep(1)
print("materialized_views():")
for r in mv["dataset"]:
    print("  ", r)
    if r[1] != "valid": bad += 1; print("   ^ NOT VALID")
for tab in ("trades", "orderbooks", "bbo", "perps_liquidity", "orderbooks_1s", "perps_trades_10s"):
    try:
        r = q(f"select count(), min(timestamp), max(timestamp) from {tab}")["dataset"][0]
        print(f"{tab}: rows={r[0]} min={r[1]} max={r[2]}")
        if r[0] == 0: bad += 1
    except Exception as e:
        bad += 1; print(f"{tab}: FAILED {e}")
d = q("select \"column\", upsertKey from table_columns('trades') where upsertKey")["dataset"]
print("trades DEDUP keys:", [x[0] for x in d])
if not d: bad += 1
print("RESULT:", "OK" if bad == 0 else f"{bad} problem(s)")
sys.exit(1 if bad else 0)
PY
echo "--- pubsub SUBSCRIBE trades SNAPSHOT 1m"
uvx --quiet --from questdb==6.1.0 --with pyarrow python3 -I - <<'PY' || rc=1
import os, questdb
db = questdb.connect(f"ws::addr={os.environ['Q_PUBSUB']};")
n = 0
with db.query("SUBSCRIBE trades SNAPSHOT 1m") as res:
    for rb in res.iter_arrow():
        n += rb.num_rows
        break
print("pubsub answered, first batch rows:", n)
PY
echo "drill took $(( $(date +%s) - t0 )) s, exit $rc"
docker logs "$NAME" 2>&1 | grep -i -E 'checkpoint|restore|error' | head -10 || true
exit $rc
