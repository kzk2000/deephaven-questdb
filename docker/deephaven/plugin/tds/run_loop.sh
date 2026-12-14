#!/bin/bash
# Repeat tests (BURN=<n> adds n CPU-burning threads inside the JVM): ONLY=<name part> REPEAT=<n> ./run_loop.sh
# (compiles the pure core once, like test.sh, and runs it in eclipse-temurin:25-jdk)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
nice -n 15 docker run --rm --cpus=2 --memory=2g -e ONLY="${ONLY:-}" -e REPEAT="${REPEAT:-1}" ${BURN:+-e BURN=$BURN} -v "$HERE/..":/w -w /w/tds eclipse-temurin:25-jdk bash -c \
  "rm -rf /tmp/o && mkdir /tmp/o && javac --release 25 -d /tmp/o \$(find src ../common/src/main/java/qdb/deephaven/common/StreamErrors.java ../common/src/main/java/qdb/deephaven/common/ProgressMarkers.java ../common/src/main/java/qdb/deephaven/common/FatalStreamException.java ../common/src/main/java/qdb/deephaven/common/FailureTracker.java -name '*.java' | xargs grep -LE '^import (io\\.deephaven|io\\.questdb|qdb\\.deephaven\\.common)') && java -Xmx512m -XX:ActiveProcessorCount=4 -cp /tmp/o qdb.deephaven.tds.TdsCoreTests"
