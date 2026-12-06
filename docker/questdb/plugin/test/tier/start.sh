#!/bin/bash
# start.sh <name> <http> <pg> <min> <pubsub> [K=V ...] -- start a node in the background, wait for HTTP
source "$(dirname "$0")/env.sh"
mkdir -p $W/$1
setsid "$HERE/node.sh" "$@" > /dev/null 2>&1 & echo $! > $W/$1.pid
for _ in $(seq 120); do curl -sf "localhost:$2/exec?query=select%201" >/dev/null && exit 0; sleep 0.5; done
echo "node $1 did not start"; tail -30 $W/$1/stdout.log; exit 1
