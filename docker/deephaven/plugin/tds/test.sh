#!/bin/bash
# Compile the pure-Java TDS core (JDK only) with its tests. Sources that import Deephaven, QuestDB or
# qdb.deephaven.common (QuestDbTds and its helpers) are left out: ../build.sh compiles those.
# and run them in eclipse-temurin:25-jdk.
#   ./test.sh            unit tests (TdsCoreTests)
#   ./test.sh bench      TdsCoreBench
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
MAIN=${1:-TdsCoreTests}; [ "$MAIN" = bench ] && MAIN=TdsCoreBench
if command -v javac >/dev/null && grep -q ' 25' <<<"$(javac -version 2>&1)"; then
  rm -rf "$HERE/target" && mkdir -p "$HERE/target"
  mapfile -t SRCS < <(find "$HERE/src" "$HERE/../common/src/main/java/qdb/deephaven/common/StreamErrors.java" "$HERE/../common/src/main/java/qdb/deephaven/common/ProgressMarkers.java" "$HERE/../common/src/main/java/qdb/deephaven/common/FatalStreamException.java" "$HERE/../common/src/main/java/qdb/deephaven/common/FailureTracker.java" -name '*.java' | xargs grep -LE "^import (io\.deephaven|io\.questdb|qdb\.deephaven\.common)")
  javac --release 25 -Xlint:all -d "$HERE/target" "${SRCS[@]}"
  java -cp "$HERE/target" "qdb.deephaven.tds.$MAIN"
else
  nice -n 15 docker run --rm --cpus=2 --memory=2g -v "$HERE/..":/w -w /w/tds eclipse-temurin:25-jdk bash -c \
    "rm -rf /tmp/o && mkdir /tmp/o && javac --release 25 -Xlint:all -d /tmp/o \$(find src ../common/src/main/java/qdb/deephaven/common/StreamErrors.java ../common/src/main/java/qdb/deephaven/common/ProgressMarkers.java ../common/src/main/java/qdb/deephaven/common/FatalStreamException.java ../common/src/main/java/qdb/deephaven/common/FailureTracker.java -name '*.java' | xargs grep -LE '^import (io\\.deephaven|io\\.questdb|qdb\\.deephaven\\.common)') && java -Xmx512m -cp /tmp/o qdb.deephaven.tds.$MAIN"
fi
