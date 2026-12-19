#!/bin/bash
# Users in the bundled Keycloak (realm "qdb"); groups are QuestDB group names (quant -> qdb-quant).
#   docker/portal/sso-user.sh add <user> <group,group> [email]   create, or update password + groups
#   docker/portal/sso-user.sh disable <user>                      cannot sign in any more; Keycloak
#                                                          sessions end, the server stops, an
#                                                          open browser loses access within 5 min
#   docker/portal/sso-user.sh list
# Password: asked for, or SSO_PASSWORD. The same works in the admin console:
# ${QDB_SSO_URL:-http://keycloak.dh.localhost:8000}/admin  (user "admin", KEYCLOAK_ADMIN_PASSWORD in .env).
set -euo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a
PREFIX=${PORTAL_GROUP_PREFIX:-qdb-}
# POST to the portal's loopback-only admin endpoint; prints its answer, fails when it cannot be reached
portal_post() {
  docker exec portal python3 -c "import sys,urllib.parse,urllib.request;print(urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8080/internal/'+sys.argv[1]+'?user='+urllib.parse.quote(sys.argv[2]),method='POST'),timeout=60).read().decode(),end='')" "$1" "$2"
}
kc() { docker exec -i keycloak /opt/keycloak/bin/kcadm.sh "$@"; }
kc config credentials --server http://localhost:8080 --realm master --user admin \
  --password "$KEYCLOAK_ADMIN_PASSWORD" >/dev/null
uid() { kc get users -r qdb -q username="$1" -q exact=true --fields id --format csv --noquotes | head -1; }
case "${1:-}" in
  add)
    U=${2:?usage: sso-user.sh add <user> <group,group> [email]}; G=${3:?groups}; E=${4:-}
    [[ $U =~ ^[a-z][a-z0-9_.-]{0,31}$ ]] || { echo "user name: lower case letters, digits, _ . - (max 32)"; exit 1; }
    ID=$(uid "$U")
    if [ -z "$ID" ]; then
      # Keycloak's user profile requires email, first and last name (else users are asked at first sign-in)
      kc create users -r qdb -s username="$U" -s enabled=true -s emailVerified=true -s email="${E:-$U@users.invalid}" \
        -s firstName="${U//[^a-z]/ }" -s lastName="user" >/dev/null
      ID=$(uid "$U")
    fi
    kc update "users/$ID" -r qdb -s enabled=true ${E:+-s email="$E"}   # (re-)enable
    PW=${SSO_PASSWORD:-}
    if [ -z "$PW" ]; then read -rsp "password for $U: " PW; echo; fi
    kc set-password -r qdb --userid "$ID" --new-password "$PW"
    # exactly these groups (prefixed ones; other groups are left alone)
    for old in $(kc get "users/$ID/groups" -r qdb --fields id,name --format csv --noquotes | awk -F, -v p="$PREFIX" 'index($2,p)==1{print $1}'); do
      kc delete "users/$ID/groups/$old" -r qdb
    done
    for g in ${G//,/ }; do
      n="$PREFIX$g"
      GID=$(kc get groups -r qdb -q search="$n" --fields id,name --format csv --noquotes | awk -F, -v n="$n" '$2==n{print $1}' | head -1)
      if [ -z "$GID" ]; then
        kc create groups -r qdb -s name="$n" >/dev/null
        GID=$(kc get groups -r qdb -q search="$n" --fields id,name --format csv --noquotes | awk -F, -v n="$n" '$2==n{print $1}' | head -1)
      fi
      kc update "users/$ID/groups/$GID" -r qdb -s realm=qdb -s userId="$ID" -s groupId="$GID" -n
    done
    echo "$U: groups $G"
    # an earlier `disable` leaves a marker in the portal that refuses the user's old sessions
    portal_post reenable "$U" || echo "warning: portal not reached; if $U was disabled before, run: docker exec portal python3 -c \"import urllib.request;urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8080/internal/reenable?user=$U',method='POST'))\"" >&2
    ;;
  disable)
    U=${2:?usage: sso-user.sh disable <user>}
    [[ $U =~ ^[a-z][a-z0-9_.-]{0,31}$ ]] || { echo "bad user name"; exit 1; }
    ID=$(uid "$U"); [ -n "$ID" ] || { echo "no such user"; exit 1; }
    kc update "users/$ID" -r qdb -s enabled=false
    kc create "users/$ID/logout" -r qdb -s realm=qdb >/dev/null 2>&1 || true   # end their sessions
    # revoke Claude connectors/tokens, mark the user offboarded, stop their server
    if portal_post offboard "$U" 2>/dev/null; then
      echo "$U disabled, server stopped"
    else
      docker stop "dh-$U" >/dev/null 2>&1 || true
      echo "$U is disabled in Keycloak, but the portal offboard FAILED: Claude grants, app keys and the" >&2
      echo "portal marker are not updated (grants and tokens stay valid up to 7 days). Fix the portal," >&2
      echo "then run this command again." >&2
      exit 1
    fi
    ;;
  list)
    kc get users -r qdb --fields username,enabled --format csv --noquotes
    ;;
  *) sed -n '2,9p' "$0"; exit 1 ;;
esac
