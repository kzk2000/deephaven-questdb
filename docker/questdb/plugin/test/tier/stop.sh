#!/bin/bash
# stop.sh <name> -- SIGTERM a node and wait
source "$(dirname "$0")/env.sh"
P=$(cat $W/$1.pid 2>/dev/null) || exit 0
kill $P 2>/dev/null
for _ in $(seq 60); do kill -0 $P 2>/dev/null || { rm -f $W/$1.pid; exit 0; }; sleep 0.5; done
kill -9 $P; rm -f $W/$1.pid
