#!/bin/bash
# Identity-header spoofing checks against a running tenants stack; exits 1 when any check fails.
# Usage: docker/portal/test/spoof_checks.sh alice
set -u
U=${1:-alice}; HERE=$(dirname "$0"); BASE=${QDB_PORTAL_URL:-http://dh.localhost:8000}
FAIL=0
check() {  # check <name> <ok: 0|1>
  if [ "$2" = 0 ]; then echo "ok   $1"; else echo "FAIL $1"; FAIL=1; fi
}
CK=$(python3 "$HERE/sso_cookie.py" "$U" | tail -1)

# 1. a signed-in user cannot become someone else with forged headers
BODY=$(curl -s -H "Cookie: $CK" -H "X-Auth-Request-Preferred-Username: ops" -H "X-Auth-Request-User: ops" \
  -H "X-Auth-Request-Groups: qdb-admin" -H "X-Qdb-Proxy-Secret: guess" "$BASE/api/me")
echo "$BODY" | grep -q "\"user\": *\"$U\"" && ! echo "$BODY" | grep -q '"ops"'; check "forged admin headers keep the caller as $U" $?

# 2. not signed in, forged headers: sent to the IdP, never served
OUT=$(curl -s -o /dev/null -w "%{http_code} %{redirect_url}" -H "X-Auth-Request-Preferred-Username: ops" \
  -H "X-Auth-Request-Groups: qdb-admin" "$BASE/api/me")
case "$OUT" in 30[1278]\ *|401\ *) RC=0 ;; *) RC=1 ;; esac
check "no session + forged headers -> redirect or 401 (got: ${OUT:0:60})" $RC

# 3. straight to the portal inside the docker network: 403 for both endpoints
RES=$(docker run --rm --network quest_ntw python:3.13-slim python3 -c "
import urllib.request as u, urllib.error as e
for path in ['/api/me', '/authz']:
    r = u.Request('http://portal:8080' + path, headers={'X-Auth-Request-Preferred-Username': 'ops',
        'X-Auth-Request-Groups': 'qdb-admin', 'X-Forwarded-Host': '$U.dh.localhost'})
    try: print(path, u.urlopen(r).status)
    except e.HTTPError as x: print(path, x.code)
    except Exception as x: print(path, 'error', x)")
echo "$RES" | sed 's/^/     /'
[ "$(echo "$RES" | grep -c ' 403$')" = 2 ]; check "direct requests without the proxy secret are 403" $?

exit $FAIL
