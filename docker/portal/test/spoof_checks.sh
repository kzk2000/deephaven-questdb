#!/bin/bash
# Identity-header spoofing checks against a running tenants stack. Usage: docker/portal/test/spoof_checks.sh alice
set -u
U=${1:-alice}; HERE=$(dirname "$0")
CK=$(python3 "$HERE/sso_cookie.py" "$U" | tail -1)
echo "signed in as $U, forged admin headers -> (must still be $U):"
curl -s -H "Cookie: $CK" -H "X-Auth-Request-Preferred-Username: ops" -H "X-Auth-Request-User: ops" \
  -H "X-Auth-Request-Groups: qdb-admin" -H "X-Qdb-Proxy-Secret: guess" http://dh.localhost:8000/api/me; echo
echo -n "not signed in, forged headers -> (must redirect to the IdP) "
curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" -H "X-Auth-Request-Preferred-Username: ops" \
  -H "X-Auth-Request-Groups: qdb-admin" http://dh.localhost:8000/api/me | cut -c1-70
echo "inside the docker network, straight to the portal -> (must be 403):"
docker run --rm --network quest_ntw python:3.13-slim python3 -c "
import urllib.request as u
for path in ['/api/me', '/authz']:
    r = u.Request('http://portal:8080' + path, headers={'X-Auth-Request-Preferred-Username': 'ops',
        'X-Auth-Request-Groups': 'qdb-admin', 'X-Forwarded-Host': '$U.dh.localhost'})
    try: print('  ', path, u.urlopen(r).status)
    except Exception as e: print('  ', path, e)"
