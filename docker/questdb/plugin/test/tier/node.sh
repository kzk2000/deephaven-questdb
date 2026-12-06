#!/bin/bash
# node.sh <name> <http> <pg> <min> <pubsub> [K=V ...] -- QuestDB + plugin with cold storage, foreground
source "$(dirname "$0")/env.sh"
N=$1; H=$2; P=$3; M=$4; S=$5; shift 5; R=$W/$N
mkdir -p $R/conf
cat > $R/conf/server.conf <<CONF
http.bind.to=0.0.0.0:$H
http.min.net.bind.to=0.0.0.0:$M
pg.net.bind.to=0.0.0.0:$P
line.tcp.enabled=false
line.udp.enabled=false
cairo.wal.purge.interval=5000
telemetry.enabled=false
CONF
unset JAVA_TOOL_OPTIONS
export QDB_PUBSUB_PORT=$S QDB_TIER_ENABLED=true QDB_TIER_NODE=$N QDB_TIER_S3_ENDPOINT=http://127.0.0.1:$S3_PORT \
  QDB_TIER_S3_BUCKET=cold QDB_TIER_S3_PREFIX=qdb/ QDB_TIER_S3_ACCESS_KEY=$S3_KEY QDB_TIER_S3_SECRET_KEY=$S3_SECRET \
  QDB_TIER_MOUNT=$W/mnt QDB_TIER_INTERVAL_SECONDS=3600 QDB_TIER_START_DELAY_SECONDS=3600 QDB_TIER_SEAL_SECONDS=2 \
  QDB_TIER_LEASE_SECONDS=30 QDB_TIER_GC_GRACE_SECONDS=5 QDB_STORAGE_POLICY_CHECK_INTERVAL=2000 \
  QDB_STORAGE_POLICY_RETRY_INTERVAL=1000 QDB_CAIRO_PARTITION_ENCODER_PARQUET_ROW_GROUP_SIZE=500
# shellcheck disable=SC2163  # "$kv" is a NAME=value pair on purpose
for kv in "$@"; do export "$kv"; done
exec $QDB_RT/bin/java -ea -Dnoebug -XX:+UseParallelGC --sun-misc-unsafe-memory-access=allow \
 --enable-native-access=io.questdb --add-opens=java.base/java.lang=io.questdb --add-opens=java.base/java.lang.reflect=io.questdb \
 --add-opens=java.base/java.nio=io.questdb --add-opens=java.base/java.time.zone=io.questdb \
 --add-exports=java.base/jdk.internal.vm=io.questdb -Xmx1g \
 -p $PLUGIN_JAR -m qdb.pubsub/qdb.pubsub.PubSubServerMain -d $R -f >> $R/stdout.log 2>&1
