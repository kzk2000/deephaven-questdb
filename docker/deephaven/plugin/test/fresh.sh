#!/bin/bash
# fresh.sh <cycle ms> <minRefresh ms>: recreate the table and restart the local Deephaven (run_dh.sh).
# Env (defaults = the local setup): QDB_HTTP QuestDB REST base URL (http://localhost:9000),
# QDB_WORK work dir for the log and report files (/tmp).
QDB_HTTP=${QDB_HTTP:-http://localhost:9000}
QDB_WORK=${QDB_WORK:-/tmp}
case "$QDB_HTTP" in  # drops / creates trades_dh: never on the stack's default (live) port
  *:9000|*:9000/) [ "${QDB_TEST_ALLOW_DEFAULT_PORTS:-}" = 1 ] || {
    echo "refusing: $QDB_HTTP is the default (live) QuestDB port; use a disposable one or QDB_TEST_ALLOW_DEFAULT_PORTS=1" >&2; exit 2; } ;;
esac
export QDB_WORK
for p in $(ps -C java -o pid=,args= | awk '/JettyMain/ {print $1}'); do kill $p; done; sleep 4
q() { curl -s -G "$QDB_HTTP/exec" --data-urlencode "query=$1" >/dev/null; }
q "drop table trades_dh"; q "create table trades_dh (timestamp timestamp_ns, exchange symbol, symbol symbol, trade_id varchar, side symbol, size double, price double) timestamp(timestamp) partition by HOUR WAL dedup upsert keys(timestamp, exchange, symbol, trade_id)"
LOG=$QDB_WORK/dh1.log
rm -f "$LOG"; (setsid nohup "$(dirname "$0")"/run_dh.sh $1 $2 "$LOG" < /dev/null &)
for _ in $(seq 1 120); do grep -qE "QDB-LATENCY-READY|Caused by" "$LOG" 2>/dev/null && break; sleep 1; done
grep -E "QDB-LATENCY-READY|Caused by" "$LOG" | cut -c1-120
