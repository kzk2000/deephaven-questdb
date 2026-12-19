#!/bin/bash
# End-to-end latency / speed of one ingest stack on the disposable e2e project (same method for every ingest build).
#   E2E_DIR=<dir> [E2E_COMPOSE_EXTRA=<images.yml>] docker/e2e/latency_run.sh <label> [seconds=600] [warmup=120]
# The stack must be up (docker/e2e/run.sh up) and nothing else may load the host: one run measures
#   receipt -> row readable in QuestDB   (latency_visible.py, host REST poller, 20 ms)
#   receipt -> Java TDS / push listener  (smooth_probe.py: listeners in e2e Deephaven; also writer stamp -> listener and
#                                         receipt -> stamp, so receipt -> stamp -> visible/listener splits)
#   CPU of e2e-questdb / e2e-deephaven / e2e-ingest (cgroup cpu.stat delta over the window) and host load
# Output: $E2E_DIR/res/latency/<label>/{probe.json,visible.json,cpu.json,load.txt}; `latency_report.py <dir>...` prints tables.
# Rust service vs the old Python image: the same script and container name (e2e-ingest) for both; the old image comes
# in through E2E_COMPOSE_EXTRA=docker/e2e/baseline-cryptofeed.yml (needs its image and feeds file, see that file).
# Browser display: only the crossarb tile has a probe (docker/e2e/crossarb_speed.sh); there is none per table.
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1
LABEL=${1:?label}; SECS=${2:-600}; WARM=${3:-120}
E2E_DIR=${E2E_DIR:?E2E_DIR}; OUT=$E2E_DIR/res/latency/$LABEL; mkdir -p "$OUT"
PYDH=(uv run -q --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 --with pandas --with pydeephaven==43.1.0 --with numpy python)
Q=http://127.0.0.1:39000
cg() { docker exec "$1" sh -c 'cat /sys/fs/cgroup/cpu.stat' | awk '/^usage_usec/{print $2}'; }
loadavg() { awk '{print $1}' /proc/loadavg; }
"${PYDH[@]}" docker/e2e/smooth_probe.py start --port 39100 || exit 1
sleep "$WARM"
"${PYDH[@]}" docker/e2e/smooth_probe.py report --reset --port 39100 >/dev/null || exit 1   # drop warm-up samples
declare -A C0; for c in e2e-questdb e2e-deephaven e2e-ingest; do C0[$c]=$(cg $c); done
T0=$(date +%s.%N); echo "load_start $(loadavg)" > "$OUT/load.txt"
( while sleep 10; do echo "$(date +%s) $(loadavg)" >> "$OUT/load.txt"; done ) & LP=$!
"${PYDH[@]}" docker/e2e/latency_visible.py --url $Q --seconds "$SECS" --out "$OUT/visible.json"
T1=$(date +%s.%N); kill $LP 2>/dev/null
python3 - "$OUT/cpu.json" "$T0" "$T1" "$(for c in e2e-questdb e2e-deephaven e2e-ingest; do echo "$c ${C0[$c]} $(cg $c)"; done)" <<'PY'
import json, sys
o, t0, t1, rows = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), sys.argv[4].splitlines()
d = t1 - t0
json.dump({"seconds": d, **{r.split()[0]: round((int(r.split()[2]) - int(r.split()[1])) / 1e6 / d, 3) for r in rows}}, open(o, "w"))
PY
"${PYDH[@]}" docker/e2e/smooth_probe.py report --port 39100 --data "$E2E_DIR/data/deephaven" > "$OUT/probe.json"
echo "done $OUT"
