#!/bin/bash
# Local build outside Docker (the image builds from source by itself, see ../Dockerfile).
#   ./build.sh <Deephaven server lib dir> <questdb-client.jar>   -> target/qdb-deephaven.jar
# lib dir: server-jetty-<v>/lib of a Deephaven release (or the image's server lib directory).
set -euo pipefail
LIB=${1:?usage: build.sh <deephaven lib dir> <questdb-client.jar>}; QC=${2:?questdb-client.jar}
HERE=$(cd "$(dirname "$0")" && pwd)
OUT="$HERE/target"
rm -rf "$OUT" && mkdir -p "$OUT/classes"
# shellcheck disable=SC2046  # find output: source paths without spaces
javac --release 25 -nowarn -cp "$LIB/*:$QC" -d "$OUT/classes" $(find "$HERE/src/main/java" -name '*.java')
jar --create --file "$OUT/qdb-deephaven.jar" -C "$OUT/classes" .
echo "built $OUT/qdb-deephaven.jar   (run Deephaven with EXTRA_CLASSPATH=<it>:$QC)"
