#!/bin/bash
# s3.sh reset|stop|start|unmount|mount -- rclone's S3 server (bucket "cold") + the read-only FUSE mount the nodes read
source "$(dirname "$0")/env.sh"
cd "$W" || exit 1
# shellcheck disable=SC2046  # `kill` of an empty pid file must pass no argument
stop_s3() { kill $(cat s3.pid 2>/dev/null) 2>/dev/null; sleep 0.5; }
start_s3() {
  mkdir -p s3data/cold
  setsid rclone serve s3 $W/s3data --addr 127.0.0.1:$S3_PORT --auth-key $S3_KEY,$S3_SECRET > s3.log 2>&1 & echo $! > s3.pid; sleep 1; }
mount_ro() {
  setsid rclone --config rclone.conf mount s3:cold mnt --read-only --vfs-cache-mode full --cache-dir vfscache \
    --dir-cache-time 5s > mount.log 2>&1 & echo $! > mount.pid
  for _ in $(seq 20); do mountpoint -q mnt && break; sleep 0.5; done; mountpoint mnt; }
# shellcheck disable=SC2046  # as above
unmount() { fusermount -u mnt 2>/dev/null || umount -l mnt 2>/dev/null; kill $(cat mount.pid 2>/dev/null) 2>/dev/null; sleep 0.5; }
case $1 in
  stop) stop_s3;;
  start) start_s3;;
  unmount) unmount;;
  mount) mount_ro;;
  reset)
    stop_s3; unmount
    rm -rf s3data vfscache; mkdir -p mnt; start_s3
    cat > rclone.conf <<CONF
[s3]
type = s3
provider = Other
access_key_id = $S3_KEY
secret_access_key = $S3_SECRET
endpoint = http://127.0.0.1:$S3_PORT
force_path_style = true
CONF
    mount_ro;;
esac
