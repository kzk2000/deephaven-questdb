#!/bin/bash
# Fresh disposable e2e stack for a latency run: down (project e2e only), wipe the QuestDB data (`down -v` removes the spool volume), copy
# the notebooks, up. Same state at the start of every run, so builds compare.
#   E2E_DIR=<dir> E2E_COMPOSE_EXTRA=<images.yml> [NOTEBOOKS_FROM=<dir with data/deephaven>] docker/e2e/latency_stack.sh
set -uo pipefail
cd "$(dirname "$0")/../.." || exit 1
E2E_DIR=${E2E_DIR:?E2E_DIR}; export E2E_DIR
bash docker/e2e/run.sh down 2>&1 | tail -3
mkdir -p "$E2E_DIR/data"   # else docker creates it as root and `prepare` cannot copy the notebooks
docker run --rm -v "$E2E_DIR/data":/d alpine:latest rm -rf /d/questdb /d/deephaven
bash docker/e2e/run.sh prepare
if [ -n "${NOTEBOOKS_FROM:-}" ]; then rm -rf "$E2E_DIR/data/deephaven"; cp -R "$NOTEBOOKS_FROM/data/deephaven" "$E2E_DIR/data/deephaven"; fi
bash docker/e2e/run.sh up 2>&1 | tail -3
