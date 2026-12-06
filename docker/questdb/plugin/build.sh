#!/bin/bash
# Local build outside Docker (the image builds from source by itself, see ../Dockerfile).
#   ./build.sh <QuestDB runtime dir | questdb.jar>     -> target/questdb-pubsub.jar
# runtime dir: the jlinked runtime of a QuestDB release (the "rt" tarball's root, /app in the image);
# questdb.jar: from the questdb-<v>-no-jre-bin release asset. Needs the JDK QuestDB runs on (25 for 10.x).
set -euo pipefail
QDB=${1:?usage: build.sh <QuestDB runtime dir | questdb.jar>}
HERE=$(cd "$(dirname "$0")" && pwd)
OUT="$HERE/target"
rm -rf "$OUT" && mkdir -p "$OUT/classes"
if [ -d "$QDB" ]; then SRCPATH=(--system "$QDB"); else SRCPATH=(--release 25 -p "$QDB"); fi
# shellcheck disable=SC2046  # find output: source paths without spaces
javac "${SRCPATH[@]}" -nowarn -d "$OUT/classes" $(find "$HERE/src/main/java" -name '*.java')
jar --create --file "$OUT/questdb-pubsub.jar" --main-class qdb.pubsub.PubSubServerMain -C "$OUT/classes" .
echo "built $OUT/questdb-pubsub.jar"
