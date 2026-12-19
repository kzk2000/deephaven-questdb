#!/bin/bash
# Runs INSIDE the pinned rust image (`make test-ingest` mounts the repository read-only at /repo): format, clippy
# with warnings as errors, tests. tests/config.rs reads the repository's config/ and compares the Rust loader with
# the Python reader; that needs python3 + PyYAML, without which it only prints SKIPPED: this script fails on it.
set -euo pipefail
cd "${1:-/repo}/docker/ingest"
rustup component add rustfmt clippy
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
apt-get update -qq
apt-get install -y -qq --no-install-recommends python3-yaml >/dev/null
log=$(mktemp)
cargo test --locked -- --nocapture 2>&1 | tee "$log"
if grep -n SKIPPED "$log"; then echo "a test was skipped"; exit 1; fi
