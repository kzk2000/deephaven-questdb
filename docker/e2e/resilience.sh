#!/bin/bash
# Writer / ingest kill tests on the e2e stack, one each. After each (WAIT s): per table rows kept arriving, 0 duplicate
# keys over the window around the kill (trades: exchange,symbol,trade_id; others: exchange,symbol,receipt_timestamp),
# ingest_stats rejections/discarded growth, and trade-id continuity (Binance aggTrade + Coinbase match ids) for
# the window: a missing id while every process stayed connected to the venue = an acknowledged row lost.
#   docker/e2e/resilience.sh [kinds...]   kinds: writer_spool qdb_restart qdb_kill cf_kill writer_nospool graceful
Q=http://127.0.0.1:39000; DC=(docker compose -p e2e -f docker-compose.yml -f docker/e2e/docker-compose.e2e.yml ${E2E_COMPOSE_EXTRA:+-f "$E2E_COMPOSE_EXTRA"})
WAIT=${WAIT:-90}; ID=docker/e2e/idgaps.py
q() { curl -sG "$Q/exec" --data-urlencode "query=$1" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["dataset"][0][0] if "dataset" in d and d["dataset"] else d.get("error"))'; }
up_cf() { for _ in 1 2 3 4 5 6; do "${DC[@]}" up -d "$@" cryptofeed >/dev/null 2>&1; [ "$(docker inspect -f "{{.State.Running}}" e2e-cryptofeed)" = true ] && return; sleep 10; done; echo "  cryptofeed did not start"; }
up_q() { for _ in 1 2 3 4 5 6; do "${DC[@]}" up -d questdb >/dev/null 2>&1; [ "$(docker inspect -f "{{.State.Running}}" e2e-questdb)" = true ] && return; sleep 10; done; echo "  questdb did not start"; }
gate() { while [ "$(awk '{print int($1)}' /proc/loadavg)" -ge 12 ]; do sleep 10; done; }
check() {  # $1 label, $2 kill time (epoch s)
  local t0=$(( $2 - 60 )) t1=$(( $2 + WAIT - 10 )) w
  w="timestamp >= ${t0}000000::timestamp and timestamp < ${t1}000000::timestamp"
  echo "== $1 (kill at $(date -d @$2 +%T))"
  for t in trades orderbooks bbo perps_liquidity; do
    if [ $t = trades ]; then k="exchange, symbol, trade_id"; else k="exchange, symbol, receipt_timestamp"; fi
    n=$(q "select count() from $t where $w")
    after=$(q "select count() from $t where timestamp > dateadd('s', -20, now())")
    dup=$(q "select count() from (select $k, count() c from $t where $w group by $k) where c > 1")
    echo "  $t: rows=$n last20s=$after duplicate_keys=$dup"
  done
  echo "  ingest_stats over the window: $(curl -sG "$Q/exec" --data-urlencode "query=select channel, max(rejections) - min(rejections) rej, max(discarded) - min(discarded) disc from ingest_stats where timestamp >= ${t0}000000::timestamp and timestamp < ${t1}000000::timestamp group by channel" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("dataset"))')"
  python3 "$ID" --from "$t0" --to "$t1" | sed 's/^/  ids: /'
}
[ $# -gt 0 ] || set -- writer_spool qdb_restart qdb_kill cf_kill writer_nospool graceful
for k in "$@"; do
  sleep 30; gate; t=$(date +%s)
  case $k in
    writer_spool) docker exec e2e-cryptofeed pkill -KILL -f src.ingest.shared_writer; sleep "$WAIT"; check "shared writer SIGKILL, spool on" "$t" ;;
    qdb_restart) "${DC[@]}" restart questdb >/dev/null 2>&1; sleep "$WAIT"; check "questdb restart" "$t" ;;
    qdb_kill) docker kill -s KILL e2e-questdb >/dev/null; sleep 5; up_q; sleep "$WAIT"; check "questdb SIGKILL + start" "$t" ;;
    cf_kill) "${DC[@]}" kill -s KILL cryptofeed >/dev/null 2>&1; up_cf; sleep "$WAIT"; check "cryptofeed container SIGKILL + start (spool replay)" "$t" ;;
    writer_nospool) E2E_SF_DIR='' up_cf --force-recreate; echo "  spool env: $(docker exec e2e-cryptofeed env | grep SF_DIR)"; sleep 60; gate; t=$(date +%s)
       docker exec e2e-cryptofeed pkill -KILL -f src.ingest.shared_writer; sleep "$WAIT"; check "shared writer SIGKILL, no spool" "$t"
       up_cf --force-recreate; echo "  spool env back: $(docker exec e2e-cryptofeed env | grep SF_DIR)" ;;
    graceful) "${DC[@]}" stop -t 30 cryptofeed >/dev/null 2>&1; up_cf; sleep "$WAIT"; check "graceful cryptofeed stop + start" "$t" ;;
  esac
done
docker logs --since 30m e2e-cryptofeed 2>&1 | grep -iE 'error|discard|lost|reject' | sort | uniq -c | sort -rn | head -8
