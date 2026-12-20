#!/bin/bash
# Compile the pure-Java TDS core (JDK only) with its tests. Sources that import Deephaven, QuestDB or
# qdb.deephaven.common (QuestDbTds and its helpers) are left out: ../build.sh compiles those.
# Without a local JDK 25 the same script runs itself in eclipse-temurin:25-jdk.
#   ./test.sh            unit tests (TdsCoreTests)
#   ./test.sh bench      TdsCoreBench
#   ONLY=<name part> REPEAT=<n> BURN=<n> ./test.sh    repeat some tests, with n CPU-burning threads beside them
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
MAIN=${1:-TdsCoreTests}; [ "$MAIN" = bench ] && MAIN=TdsCoreBench
if ! { command -v javac >/dev/null && grep -q ' 25' <<<"$(javac -version 2>&1)"; }; then
  exec nice -n 15 docker run --rm --cpus=2 --memory=2g -e TDS_TEST_OUT=/tmp/o -e ONLY -e REPEAT -e BURN -v "$HERE/..":/w -w /w/tds \
    eclipse-temurin:25-jdk bash /w/tds/test.sh "$@"
fi
OUT=${TDS_TEST_OUT:-$HERE/target}
COMMON="$HERE/../common/src/main/java/qdb/deephaven/common"
rm -rf "$OUT" && mkdir -p "$OUT"
mapfile -t SRCS < <(find "$HERE/src" "$COMMON/StreamErrors.java" "$COMMON/ProgressMarkers.java" "$COMMON/FatalStreamException.java" "$COMMON/FailureTracker.java" "$COMMON/ResumeOverflow.java" -name "*.java" -print0 | xargs -0 grep -LE "^import (io\.deephaven|io\.questdb|qdb\.deephaven\.common)")
javac --release 25 -Xlint:all -d "$OUT" "${SRCS[@]}"
java -Xmx512m -cp "$OUT" "qdb.deephaven.tds.$MAIN"
