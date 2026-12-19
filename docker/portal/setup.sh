#!/bin/bash
# One-time setup for multi-tenant mode: secrets in .env, images, start, first admin user.
#   docker/portal/setup.sh            then open http://dh.localhost:8000
set -euo pipefail
cd "$(dirname "$0")/../.."
rand() { python3 -c "import secrets;print(secrets.token_urlsafe(${1:-32}))"; }
touch .env
docker/portal/env-migrate.sh .env      # CRYPTOFEED_TOKEN of an older .env becomes INGEST_TOKEN
add() { grep -q "^$1=" .env || { echo "$1=$2" >> .env; echo "  .env: $1 set"; }; }
add COMPOSE_PROFILES keycloak                 # the bundled identity provider; remove to use Okta & co
add QDB_JWT_SECRET "$(rand)"                  # QuestDB verifies user/service tokens with it
add PORTAL_SECRET "$(rand)"
add PORTAL_PROXY_SECRET "$(rand)"             # Traefik -> portal: proof that identity headers are genuine
add QDB_ADMIN_PASSWORD "$(rand 18)"           # QuestDB admin (REST, web console, Postgres wire)
add QDB_OIDC_CLIENT_SECRET "$(rand)"          # oauth2-proxy <-> identity provider
add OAUTH2_PROXY_COOKIE_SECRET "$(python3 -c 'import os,base64;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
add KEYCLOAK_ADMIN_PASSWORD "$(rand 18)"      # Keycloak admin console (master realm, user "admin")
add KEYCLOAK_DB_PASSWORD "$(rand)"
# Keycloak's SSL policy: "none" while served over plain http (local), "all" behind TLS. ("external"
# would refuse this stack's docker subnet, 100.223.1.0/24, which Keycloak counts as public.)
add QDB_SSO_SSL_REQUIRED none
set -a; . ./.env; set +a
# ingest service account: admin, because the ingest service also creates its tables and views
add INGEST_TOKEN "$(QDB_JWT_SECRET=$QDB_JWT_SECRET python3 docker/portal/portal.py mint ingest admin 3650)"
chmod 600 .env
docker/portal/preflight.sh                # the main stack shares the subnet: refuse before building
C="docker compose -f docker-compose.yml -f docker-compose.tenants.yml"
docker compose build deephaven            # the per-user server image (deephaven-qdb:43.1)
$C build questdb ingest portal
$C up -d
if [[ ",${COMPOSE_PROFILES:-}," == *",keycloak,"* ]]; then
  echo "waiting for Keycloak..."
  for _ in $(seq 1 90); do
    docker exec keycloak /opt/keycloak/bin/kcadm.sh config credentials --server http://localhost:8080 \
      --realm master --user admin --password "$KEYCLOAK_ADMIN_PASSWORD" >/dev/null 2>&1 && break
    sleep 2
  done
  # the realm file applies it to "qdb" on first import; the admin console's realm too
  docker exec keycloak /opt/keycloak/bin/kcadm.sh update realms/master -s "sslRequired=${QDB_SSO_SSL_REQUIRED:-none}"
  if [ -z "$(docker exec keycloak /opt/keycloak/bin/kcadm.sh get users -r qdb -q briefRepresentation=true --fields username --format csv --noquotes 2>/dev/null)" ]; then
    echo "First user (an administrator):"
    read -rp "user name: " U
    docker/portal/sso-user.sh add "$U" admin
  fi
fi
echo "Ready: ${QDB_PORTAL_URL:-http://dh.localhost:8000}   (add users: docker/portal/sso-user.sh add <user> <groups>)"
