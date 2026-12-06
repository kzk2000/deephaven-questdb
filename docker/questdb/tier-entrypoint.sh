#!/bin/bash
# Cold storage (qdb.tier): mount the bucket read-only at QDB_TIER_MOUNT, then hand over to the
# stock QuestDB entrypoint unchanged. Without QDB_TIER_ENABLED=true this only execs it.
#   QDB_TIER_MOUNT_MODE=rclone (default)  mount here with rclone (needs /dev/fuse + CAP_SYS_ADMIN)
#   QDB_TIER_MOUNT_MODE=external          the mount is provided (e.g. a host mount bind-mounted in)
set -euo pipefail
if [ "${QDB_TIER_ENABLED:-false}" = "true" ] && [ "${QDB_TIER_MOUNT_MODE:-rclone}" = "rclone" ]; then
  MNT=${QDB_TIER_MOUNT:-/mnt/qdb-cold}
  secret() { local f="${1}_FILE"; if [ -n "${!f:-}" ]; then cat "${!f}"; else echo "${!1:-}"; fi; }
  export RCLONE_CONFIG=/dev/null
  export RCLONE_S3_PROVIDER=${QDB_TIER_S3_PROVIDER:-Other}
  export RCLONE_S3_ENDPOINT=${QDB_TIER_S3_ENDPOINT:?QDB_TIER_S3_ENDPOINT is required}
  export RCLONE_S3_REGION=${QDB_TIER_S3_REGION:-us-east-1}
  export RCLONE_S3_FORCE_PATH_STYLE=true
  export RCLONE_S3_ACCESS_KEY_ID; RCLONE_S3_ACCESS_KEY_ID=$(secret QDB_TIER_S3_ACCESS_KEY)
  export RCLONE_S3_SECRET_ACCESS_KEY; RCLONE_S3_SECRET_ACCESS_KEY=$(secret QDB_TIER_S3_SECRET_KEY)
  BUCKET=${QDB_TIER_S3_BUCKET:?QDB_TIER_S3_BUCKET is required}
  if [ "${QDB_TIER_CREATE_BUCKET:-false}" = "true" ]; then
    for i in $(seq 30); do rclone mkdir ":s3:$BUCKET" && break; echo "tier: waiting for $RCLONE_S3_ENDPOINT"; sleep 2; done
  fi
  CACHE=${QDB_TIER_CACHE_DIR:-/var/cache/qdb-tier}
  mkdir -p "$MNT" "$CACHE"
  # read-only, whole-file cache on local disk (bounded), short directory cache so a new upload
  # shows up within seconds; QuestDB reads remote partitions through this cache
  rclone mount ":s3:$BUCKET" "$MNT" --read-only --allow-other --daemon \
    --vfs-cache-mode full --vfs-cache-max-size "${QDB_TIER_CACHE_SIZE:-20G}" \
    --vfs-cache-max-age "${QDB_TIER_CACHE_MAX_AGE:-720h}" \
    --cache-dir "$CACHE/vfs" --dir-cache-time 10s \
    --log-file "$CACHE/mount.log" --log-level NOTICE
  for i in $(seq 60); do mountpoint -q "$MNT" && break; sleep 0.5; done
  mountpoint -q "$MNT" || { echo "tier: could not mount $BUCKET at $MNT (see $CACHE/mount.log)"; exit 1; }
  echo "tier: $BUCKET mounted read-only at $MNT"
fi
exec /docker-entrypoint.sh "$@"
