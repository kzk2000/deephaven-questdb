#!/bin/bash
# acl_checks.py against a disposable ACL QuestDB (recipe of the script's docstring), ports 39600/39610, then removed.
set -u
D=$(mktemp -d); chmod 755 "$D"; : > "$D/acl.conf"; chmod 666 "$D/acl.conf"   # QuestDB runs as a non-root user: a 700 dir hides the grants file
docker run -d --rm --name e2e-acl --cpus=1 -p 127.0.0.1:39600:9000 -p 127.0.0.1:39610:9010 -v "$D:/acl" \
  -e QDB_ACL_JWT_HS256_SECRET=acl-test-secret-0123456789abcdef -e QDB_ACL_GRANTS_FILE=/acl/acl.conf \
  -e QDB_HTTP_USER=admin -e QDB_HTTP_PASSWORD=quest "${QDB_IMAGE:-e2e-questdb:final}" >/dev/null
sleep 25
QDB_HTTP=http://127.0.0.1:39600 QDB_PUBSUB=127.0.0.1:39610 ACL_FILE="$D/acl.conf" ACL_SECRET=acl-test-secret-0123456789abcdef \
  uv run --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 python docker/questdb/plugin/test/acl_checks.py
rc=$?
# Basic user:<jwt> expiry on the same ACL server (hardening branch)
QDB_HTTP=http://127.0.0.1:39600 QDB_PUBSUB=127.0.0.1:39610 ACL_FILE="$D/acl.conf" ACL_SECRET=acl-test-secret-0123456789abcdef \
  uv run --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 python docker/e2e/hardening_checks.py basicjwt || rc=1
docker rm -f e2e-acl >/dev/null; rm -rf "$D"; exit $rc
