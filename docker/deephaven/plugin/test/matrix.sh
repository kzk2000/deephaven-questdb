#!/bin/bash
# matrix.sh: rows/s=300 for 20 s per cell
for cfg in "250 0" "250 1000000" "100 1000000"; do
  set -- $cfg
  "$(dirname "$0")"/fresh.sh $1 $2 >/dev/null
  label="cycle=${1}ms $( [ $2 = 0 ] && echo 'requestRefresh on push' || echo 'no requestRefresh (cycle-paced)')"
  for f in 0.1 0.01; do
    echo "== $label | client flush ${f}s"
    "$(dirname "$0")"/measure.sh 20 300 $f | grep -E "arrival|blink:"
  done
  python3 "$(dirname "$0")"/verify.py | tail -1
done
