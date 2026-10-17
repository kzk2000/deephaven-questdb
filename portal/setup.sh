#!/bin/bash
# One-time setup for multi-tenant mode: secrets in .env, images, first admin user.
#   portal/setup.sh && docker compose -f docker-compose.yml -f docker-compose.tenants.yml up -d
set -euo pipefail
cd "$(dirname "$0")/.."
rand() { python3 -c "import secrets;print(secrets.token_urlsafe(32))"; }
touch .env
add() { grep -q "^$1=" .env || { echo "$1=$2" >> .env; echo "  .env: $1 set"; }; }
add QDB_JWT_SECRET "$(rand)"
add PORTAL_SECRET "$(rand)"
add QDB_ADMIN_PASSWORD "$(rand)"
set -a; . ./.env; set +a
# ingest service account: admin, because cryptofeed also creates its tables and views
add CRYPTOFEED_TOKEN "$(QDB_JWT_SECRET=$QDB_JWT_SECRET python3 portal/portal.py mint cryptofeed admin 3650)"
chmod 600 .env
docker compose -f docker-compose.yml -f docker-compose.tenants.yml build questdb cryptofeed portal
docker compose build deephaven   # the per-user server image (deephaven-qdb:42.6)
if [ ! -s portal/users.conf ] || ! grep -q '^[a-z]' portal/users.conf; then
  echo "First portal user (an admin):"
  read -rp "user name: " U
  portal/adduser.sh "$U" admin
fi
echo "Next: docker compose -f docker-compose.yml -f docker-compose.tenants.yml up -d   then open http://localhost:8080"
