#!/bin/bash
# Compiles the plugin against a QuestDB runtime and runs the pure-logic unit checks (no server, no Docker).
#   ./run.sh <QuestDB runtime dir (/app of the image)>
set -euo pipefail
QDB=${1:?usage: run.sh <QuestDB runtime dir>}
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT
# shellcheck disable=SC2046  # find output: source paths without spaces
javac --system "$QDB" -nowarn -d "$OUT" $(find "$HERE/../../src/main/java" -name '*.java') "$HERE/GuardsCheck.java" "$HERE/NullRecordCheck.java" "$HERE/GrantsCheck.java" "$HERE/SecurityContextCheck.java"
java -cp "$OUT" qdb.pubsub.GuardsCheck
"$QDB/bin/java" -cp "$OUT" qdb.pubsub.NullRecordCheck
"$QDB/bin/java" -cp "$OUT" qdb.acl.GrantsCheck
"$QDB/bin/java" -cp "$OUT" qdb.acl.SecurityContextCheck
