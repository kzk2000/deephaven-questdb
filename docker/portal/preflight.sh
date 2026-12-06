#!/usr/bin/env bash
# Fail fast when the main stack still holds the subnet the tenant stack's network `quest_ntw`
# needs (both use 100.223.1.0/24; Docker would answer "Pool overlaps" mid-way).
set -euo pipefail
for n in $(docker network ls --format '{{.Name}}'); do
  [[ "$n" == quest_ntw ]] && continue
  if docker network inspect "$n" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' | grep -qw '100.223.1.0/24'; then
    echo "error: network '$n' (the main stack) already uses 100.223.1.0/24; stop the main stack first: make down" >&2
    exit 1
  fi
done
