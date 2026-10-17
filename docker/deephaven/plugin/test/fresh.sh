#!/bin/bash
# fresh.sh <cycle ms> <minRefresh ms>: recreate the table and restart Deephaven
for p in $(ps -C java -o pid=,args= | awk '/JettyMain/ {print $1}'); do kill $p; done; sleep 4
q() { curl -s -G http://localhost:9000/exec --data-urlencode "query=$1" >/dev/null; }
q "drop table trades_dh"; q "create table trades_dh (timestamp timestamp_ns, exchange symbol, symbol symbol, trade_id varchar, side symbol, size double, price double) timestamp(timestamp) partition by HOUR WAL dedup upsert keys(timestamp, exchange, symbol, trade_id)"
rm -f /tmp/dh1.log; (setsid nohup "$(dirname "$0")"/run_dh.sh $1 $2 /tmp/dh1.log < /dev/null &)
for i in $(seq 1 120); do grep -qE "QDB-LATENCY-READY|Caused by" /tmp/dh1.log 2>/dev/null && break; sleep 1; done
grep -E "QDB-LATENCY-READY|Caused by" /tmp/dh1.log | cut -c1-120
