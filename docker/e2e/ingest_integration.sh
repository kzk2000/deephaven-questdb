#!/bin/bash
# docker/ingest/tests/integration.py against the e2e QuestDB (39000). The script truncates trades and kills / stops /
# starts the QuestDB container, so the e2e ingest is stopped meanwhile and started again at the end.
# The probe binary (examples/probe) is built in a capped container with the toolchain image of `make test-ingest`
# unless INGEST_PROBE names one. Env: E2E_DIR (/tmp/e2e), E2E_COMPOSE_EXTRA like run.sh.
# It also starts an empty throwaway QuestDB (e2e-schema-questdb, 127.0.0.1:39003, image of e2e-questdb) and compares a
# fresh init with docker/ingest/tests/golden/schema.json; SCHEMA_UPDATE=1 rewrites that file instead (review the diff).
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1
E2E_DIR=${E2E_DIR:-/tmp/e2e}; export E2E_DIR
DC=(docker compose -p e2e -f docker-compose.yml -f docker/e2e/docker-compose.e2e.yml ${E2E_COMPOSE_EXTRA:+-f "$E2E_COMPOSE_EXTRA"})
probe=${INGEST_PROBE:-}
if [ -z "$probe" ]; then
  img=$(sed -n 's/^RUST_IMAGE ?= //p' Makefile); mkdir -p "$E2E_DIR/ingest-target"
  docker run --rm --cpus=2 --memory=4g -u "$(id -u):$(id -g)" -e HOME=/tmp -e CARGO_HOME=/tmp/cargo \
    -e CARGO_TARGET_DIR=/target -v "$PWD/docker/ingest:/work:ro" -v "$E2E_DIR/ingest-target:/target" -w /work "$img" \
    cargo build --locked --release --examples || exit 1
  probe=$E2E_DIR/ingest-target/release/examples/probe
fi
"${DC[@]}" stop ingest
qimg=$(docker inspect -f '{{.Config.Image}}' e2e-questdb) || exit 1
docker rm -f e2e-schema-questdb >/dev/null 2>&1
docker run -d --rm --name e2e-schema-questdb --cpus=1 --memory=2g -p 127.0.0.1:39003:9000 "$qimg" >/dev/null || exit 1
python3 docker/ingest/tests/integration.py --questdb 127.0.0.1:39000 --container e2e-questdb --probe "$probe" \
  --fresh-questdb 127.0.0.1:39003 ${SCHEMA_UPDATE:+--update-golden}; rc=$?
docker rm -f e2e-schema-questdb >/dev/null 2>&1
"${DC[@]}" start ingest
exit $rc
