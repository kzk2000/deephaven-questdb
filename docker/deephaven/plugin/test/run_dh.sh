#!/bin/bash
# run_dh.sh <targetCycleMillis> <minRefreshMillis> <logfile>
# Env: DH_HOME (unpacked server-jetty-<v> release), QDB_PLUGIN_JARS (colon list, default the three ../target/qdb-deephaven-*.jar),
# QDB_CLIENT_JAR (questdb-client-<v>.jar), JAVA_HOME (JDK 25+: the plugin is built with --release 25).
# Optional: QDB_WORK (/tmp) work dir for report/dump/data files. QuestDB + pub/sub on localhost:9010.
WORK=${QDB_WORK:-/tmp}
HERE=$(cd "$(dirname "$0")" && pwd)
: "${DH_HOME:?set DH_HOME}" "${QDB_CLIENT_JAR:?set QDB_CLIENT_JAR}"
export PATH=${JAVA_HOME:+$JAVA_HOME/bin:}$PATH
# qdb-deephaven-testprobe.jar (LatencyProbe, built by build.sh) is test-only and is added here, not by default
export EXTRA_CLASSPATH=${QDB_PLUGIN_JARS:-$HERE/../target/qdb-deephaven-common.jar:$HERE/../target/qdb-deephaven-push.jar:$HERE/../target/qdb-deephaven-tds.jar}:${QDB_TESTPROBE_JAR:-$HERE/../target/qdb-deephaven-testprobe.jar}:$QDB_CLIENT_JAR
export START_OPTS="-Xmx2g -Ddeephaven.console.type=groovy -Ddeephaven.application.dir=$HERE/app.d \
 -DPeriodicUpdateGraph.targetCycleDurationMillis=$1 -Dqdb.minRefreshMillis=$2 -Dqdb.work=$WORK -Dqdb.report=$WORK/qdb_report.txt \
 -Dauthentication.psk=test -Ddeephaven.dataDir=$WORK/dhdata -Dhttp.port=10000"
mkdir -p "$WORK/dhdata"
export JAVA_OPTS="-XX:+UseG1GC -XX:MaxGCPauseMillis=100"
exec "$DH_HOME"/bin/start > $3 2>&1
