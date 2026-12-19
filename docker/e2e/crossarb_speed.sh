#!/bin/bash
# Crossarb speed test on the e2e stack (orderbooks ON, all 5 perp venues), see README.md "Crossarb speed".
# One config (the running e2e ingest). The probe (docker/e2e/probe/server_probe.py) is exec()d in the
# E2E Deephaven only (port 39100; refuses anything else), writes /data/storage/probe/*.csv (= $E2E_DIR/data/deephaven/probe),
# browser.py kpi watches the "Best live net edge" tile, analyze.py prints the hop table.
#   docker/e2e/crossarb_speed.sh [seconds=300]
set -u
cd "$(dirname "$0")/../.." || exit 1
E2E_DIR=${E2E_DIR:-/tmp/e2e}; SECS=${1:-300}; OUT=${OUT:-$E2E_DIR/res/speed}; mkdir -p "$OUT"
UVPY=(uv run -q --no-project --with pydeephaven==43.1.0 --with pyarrow==26.0.0 python)
"${UVPY[@]}" - <<'EOF'
from pydeephaven import Session
s = Session(host="localhost", port=39100)
s.run_script(open("docker/e2e/probe/server_probe.py").read())
s.close()
EOF
uv run -q --no-project --with playwright python docker/e2e/probe/browser.py kpi --out "$OUT/browser.jsonl" --seconds "$SECS" || exit 1
"${UVPY[@]}" - <<'EOF'
from pydeephaven import Session
s = Session(host="localhost", port=39100)
s.run_script("_pr_stop()")
s.close()
EOF
sleep 3
python3 docker/e2e/probe/analyze.py "$E2E_DIR/data/deephaven/probe" "$OUT/browser.jsonl" | tee "$OUT/hops.txt"
