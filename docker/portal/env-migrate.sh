#!/bin/bash
# Renames keys of an existing .env that the Rust ingest service renamed. Idempotent; run by setup.sh.
#   docker/portal/env-migrate.sh [env file]      (default .env)
# CRYPTOFEED_TOKEN (the Python ingest's service token) becomes INGEST_TOKEN with the same value: it is an
# admin token that stays valid, so nothing has to be minted again. If INGEST_TOKEN already exists, the old
# line is only dropped.
set -euo pipefail
f=${1:-.env}
[ -f "$f" ] || exit 0
if grep -q '^CRYPTOFEED_TOKEN=' "$f"; then
  if grep -q '^INGEST_TOKEN=' "$f"; then
    sed -i '/^CRYPTOFEED_TOKEN=/d' "$f"
  else
    sed -i 's/^CRYPTOFEED_TOKEN=/INGEST_TOKEN=/' "$f"
    echo "  $f: CRYPTOFEED_TOKEN taken over as INGEST_TOKEN"
  fi
fi
