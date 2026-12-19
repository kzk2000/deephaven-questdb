#!/bin/bash
# docker/ingest/tests/integration.py against the e2e QuestDB (39000). The script truncates trades and kills / stops /
# starts the QuestDB container, so the e2e ingest is stopped meanwhile and started again at the end.
# The probe binary (examples/probe) is built in a capped container with the toolchain image of `make test-ingest`
# unless INGEST_PROBE names one. Env: E2E_DIR (/tmp/e2e), E2E_COMPOSE_EXTRA like run.sh.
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
python3 docker/ingest/tests/integration.py --questdb 127.0.0.1:39000 --container e2e-questdb --probe "$probe"; rc=$?
"${DC[@]}" start ingest
exit $rc
