#!/bin/bash
# measure.sh <seconds> <rows/s> <flush seconds>
# Env: QDB_WORK (/tmp) = dir shared with the Deephaven JVM; QDB_HTTP (http://localhost:9000) for the ingest.
R=${QDB_WORK:-/tmp}/qdb_report.txt
echo reset > $R.cmd; sleep 1.5
NO_PROXY=localhost python3 "$(dirname "$0")"/trades_ingest.py $1 $2 $3
sleep 2; echo report > $R.cmd; sleep 1.5; cat $R
