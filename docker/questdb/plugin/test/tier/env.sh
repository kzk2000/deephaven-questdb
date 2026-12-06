# shellcheck shell=bash
# shared settings for the cold-storage test bed (sourced by the scripts here)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export W=${TIER_TEST_DIR:-/tmp/qdb-tier-test}            # nodes, S3 data, mount, cache
export QDB_RT=${QDB_RT:?set QDB_RT to a QuestDB runtime built with questdb-patches (build-runtime.sh)}
export PLUGIN_JAR=${PLUGIN_JAR:-$HERE/../../target/questdb-pubsub.jar}
export S3_PORT=${S3_PORT:-9500} S3_KEY=${S3_KEY:-tieraccesskey} S3_SECRET=${S3_SECRET:-tiersecretkey12345}
mkdir -p "$W"
