# Cold-storage tests (outside Docker)

Two QuestDB nodes (a third for bootstrap) share one bucket: rclone's S3 server on
`127.0.0.1:9500`, read through a read-only rclone FUSE mount, as in the image.

Needs: JDK 25 (`javac`, `jlink`, `jimage`), `git`, `rclone`, FUSE, Python 3, and the released
QuestDB runtime (the `questdb-<v>-rt-linux-x86-64.tar.gz` asset, or `/app` of the image).

```bash
./build-runtime.sh /path/to/questdb-10.2.0-rt-linux-x86-64 /tmp/qdb-rt   # QuestDB + questdb-patches, no Maven
(cd ../.. && ./build.sh /tmp/qdb-rt)                                       # the plugin
export QDB_RT=/tmp/qdb-rt          # TIER_TEST_DIR=/tmp/qdb-tier-test holds nodes, bucket, mount
python3 e2e.py                     # ~5 min (302 s on 10.2.0), ALL PASSED
python3 stress.py                  # ~2 min: ingest + late rows into remote partitions while tiering
```

Ports: nodes a/b/c/d on HTTP 9100/9200/9300/9400 (PG 8822-8825, pub/sub 9110-9410).
Leftover processes: `./stop.sh a` (b, c, d), `./s3.sh stop`, `fusermount -u $TIER_TEST_DIR/mnt`.

Without a local JDK 25 / rclone, the in-image way (used for the 10.2.0 run): run inside a container of the built image, whose `/app` already is
the patched runtime (its own network namespace, so the ports cannot clash with a running stack):

```bash
docker run --rm --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor:unconfined \
  -v $PWD:/tier:ro -e QDB_RT=/app -e PLUGIN_JAR=/app/plugins/questdb-pubsub.jar \
  --entrypoint bash questdb-pubsub:<tag> -c 'microdnf install -y python3 procps-ng; cd /tier && python3 e2e.py'
```
