#!/bin/bash
# Local build outside Docker (the image builds from source by itself, see ../Dockerfile).
#   ./build.sh <Deephaven server lib dir> <questdb-client.jar>
#   -> target/qdb-deephaven-common.jar, qdb-deephaven-push.jar, qdb-deephaven-tds.jar
# lib dir: server-jetty-<v>/lib of a Deephaven release (or the image's server lib directory).
# Modules, in dependency order: common (shared API) <- push (QuestDb.blink/ring/appendOnly)
#                                                  <- tds  (QuestDbTds, the TableDataService)
# push and tds depend on common only, never on each other.
set -euo pipefail
LIB=${1:?usage: build.sh <deephaven lib dir> <questdb-client.jar>}; QC=${2:?questdb-client.jar}
HERE=$(cd "$(dirname "$0")" && pwd)
OUT="$HERE/target"
rm -rf "$OUT" && mkdir -p "$OUT"
CP="$LIB/*:$QC"
JARS=""
for m in common push tds; do
  [ -d "$HERE/$m/src/main/java" ] || continue
  mkdir -p "$OUT/classes-$m"
  # shellcheck disable=SC2046  # find output: source paths without spaces
  javac --release 25 -nowarn -cp "$CP" -d "$OUT/classes-$m" $(find "$HERE/$m/src/main/java" -name '*.java')
  jar --create --file "$OUT/qdb-deephaven-$m.jar" -C "$OUT/classes-$m" .
  JARS="$JARS:$OUT/qdb-deephaven-$m.jar"
  if [ "$m" = common ]; then CP="$CP:$OUT/qdb-deephaven-common.jar"; fi  # push and tds see common only
done
# Test-only helper (LatencyProbe for test/app.d/*.groovy): its own jar, never on the production classpath
if [ -d "$HERE/test/src" ]; then
  mkdir -p "$OUT/classes-test"
  # shellcheck disable=SC2046
  javac --release 25 -nowarn -cp "$CP" -d "$OUT/classes-test" $(find "$HERE/test/src" -name '*.java')
  jar --create --file "$OUT/qdb-deephaven-testprobe.jar" -C "$OUT/classes-test" .
fi
echo "built $OUT/qdb-deephaven-{common,push,tds}.jar"
echo "(test only: $OUT/qdb-deephaven-testprobe.jar, run_dh.sh adds it)"
echo "run Deephaven with EXTRA_CLASSPATH=${JARS#:}:$QC"
