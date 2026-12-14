#!/bin/bash
# Ingest switches end to end: INGEST_ORDERBOOKS=0 (orderbooks gets no new rows; trades / bbo / perps_liquidity
# keep flowing; health_check; the dashboards degrade without errors: crossarb keeps its bbo venues, perps
# liquidity stays fresh), then BOOKS_WRITER=per_worker, then back to the defaults (recovery).
Q=http://127.0.0.1:39000; DC=(docker compose -p e2e -f docker-compose.yml -f docker/e2e/docker-compose.e2e.yml ${E2E_COMPOSE_EXTRA:+-f "$E2E_COMPOSE_EXTRA"})
SETTLE=${SETTLE:-90}
q() { curl -sG "$Q/exec" --data-urlencode "query=$1" | python3 -c 'import sys,json;print(json.load(sys.stdin)["dataset"][0][0])'; }
gate() { while [ "$(awk '{print int($1)}' /proc/loadavg)" -ge 12 ]; do sleep 10; done; }
dash() {  # crossarb / perps state + new Deephaven log errors since $1
  uv run -q --no-project --with pydeephaven==43.1.0 --with pyarrow==26.0.0 python - "$1" <<'EOF'
import sys, time, subprocess
from pydeephaven import Session
s = Session(host="localhost", port=39100)
s.run_script("cs_sw = ca_latest.update_view(['AgeS = (epochNanos(now()) - TsNs) / 1e9']).view(['Symbol', 'Venue', 'AgeS'])")
rows = s.open_table("cs_sw").to_arrow().to_pylist()
fresh = sorted({r["Venue"] for r in rows if r["AgeS"] < 10})
stale = sorted({r["Venue"] for r in rows if r["AgeS"] >= 10})
s.run_script("cs_sw2 = ca_bbo_push.tail(500).update_view(['AgeS = (epochNanos(now()) - epochNanos(receipt_timestamp)) / 1e9']).view(['AgeS'])")
liq = [r["AgeS"] for r in s.open_table("cs_sw2").to_arrow().to_pylist()]
s.close()
log = subprocess.run(["docker", "logs", "--since", sys.argv[1], "e2e-deephaven"], capture_output=True, text=True)
errs = [l for l in (log.stdout + log.stderr).splitlines() if ("ERROR" in l or "Traceback" in l) and "KeyError: 'Key" not in l]
print(f"  crossarb venues fresh(<10s)={fresh} stale={stale}; newest bbo push row age {min(liq or [-1]):.1f}s; DH log ERROR lines since switch: {len(errs)} {errs[:2]}")
EOF
}
for mode in ${MODES:-INGEST_ORDERBOOKS=0 BOOKS_WRITER=per_worker INGEST_ORDERBOOKS=1}; do
  ob=on; [ "$mode" = INGEST_ORDERBOOKS=0 ] && ob=off
  gate; since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  for _ in 1 2 3 4 5 6; do  # a recreate during a load pause fails on the questdb healthcheck: retry until the env is applied
    env "$mode" "${DC[@]}" up -d --force-recreate cryptofeed >/dev/null 2>&1
    docker exec e2e-cryptofeed env 2>/dev/null | grep -qx "$mode" && break; sleep 15
  done
  docker update --cpus=1.5 e2e-cryptofeed >/dev/null; echo "  container env: $(docker exec e2e-cryptofeed env | grep -E '^(INGEST_ORDERBOOKS|BOOKS_WRITER)=' | tr '\n' ' ')"
  sleep "$SETTLE"
  echo "$mode: orderbooks 60s=$(q "select count() from orderbooks where timestamp>dateadd('s',-60,now())") trades 60s=$(q "select count() from trades where timestamp>dateadd('s',-60,now())") bbo 60s=$(q "select count() from bbo where timestamp>dateadd('s',-60,now())") liquidity 60s=$(q "select count() from perps_liquidity where timestamp>dateadd('s',-60,now())") shared_writer_procs=$(docker exec e2e-cryptofeed sh -c 'ps aux | grep -c "[s]hared_writer"')"
  uv run -q --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 python scripts/health_check.py --url "$Q" --orderbooks $ob 2>&1 | sed 's/^/  health: /' | head -8
  dash "$since"
done
