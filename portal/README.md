# Multi-tenant mode: one Deephaven server per user

```
browser ──login──▶ portal :8080 ──Docker API──▶ dh-<user> container (Deephaven + qdb plugin)
   │                   │ mints a QuestDB token,          │ QDB_TOKEN_FILE=/run/qdb/token
   │                   │ writes it into the container    │
   └──▶ traefik :8000 ─┴──▶ <user>.dh.localhost ─────────┘──▶ QuestDB (ACL)  push :9010, QWP/REST :9000
```

- **Portal** (`portal.py`, Python standard library only): users file login, session cookie, one
  container per user (created on first login, reused after), memory/CPU caps, notebooks in a
  per-user volume, the repo notebooks read-only at `notebooks/shared`.
- **Own URL per server** (like the Deephaven demo controller): Traefik routes
  `<user>.<PORTAL_DOMAIN>` to that user's container from docker labels; the link carries the
  server's pre-shared key, so it signs straight in. Anyone given the link works in that server
  *with its owner's data access*.
- **Data access is enforced by QuestDB**, not by Deephaven: each server holds only a short-lived
  token (`sub` = user, `groups` from the users file). The `qdb.acl` plugin checks it on REST,
  QWP and push subscriptions against `conf/acl.conf` (table, view and column grants; edits apply
  within a second, and live streams on a revoked grant end within 5 s).
- **Lifecycle**: tokens are refreshed while the user is active; a server whose owner has not
  logged in for `PORTAL_SESSION_HOURS` (12) is stopped; removing a user from `users.conf` stops
  their server within a minute.

## Run

```bash
portal/setup.sh                       # secrets in .env, images, first admin user
docker compose -f docker-compose.yml -f docker-compose.tenants.yml up -d
open http://localhost:8080
portal/adduser.sh alice quant 16g 4   # more users: <user> <groups> [mem] [cpus]
```

Grants: `portal/conf/acl.conf`. Groups: `portal/users.conf`. Remote users need a wildcard DNS
record (`*.dh.example.com`) and `PORTAL_DOMAIN=dh.example.com`; for TLS, give Traefik a
`websecure` entry point and a certificate resolver and set the `PORTAL_SCHEME` /
`PORTAL_TRAEFIK_*` variables (see `docker-compose.tenants.yml`).

In notebooks, `qdb_java.push_table(...)` (Java) picks the token up by itself; Python QuestDB
connections go through `qdb_auth.conf("ws::addr=questdb:9010;")`. Postgres wire (8812) is
admin-only in this mode.

## Notes

- The portal and Traefik mount the Docker socket: treat them as root on the host.
- Ingest (cryptofeed) runs as a service account (`CRYPTOFEED_TOKEN`, group `admin` because it
  also creates tables); a pure writer only needs `insert <table>`.
- Single sign-on: replace `App.authenticate` with an OIDC login; QuestDB can verify an identity
  provider's RS256 tokens directly (`QDB_ACL_JWT_RS256_PUBLIC_KEY_FILE`, `QDB_ACL_JWT_ISSUER`).
- Tested end to end (stand-in images): login → server ready in ~16 s → live tables exact vs
  QuestDB; per-user denials; token expiry with live streams; grant revoke/restore mid-stream
  (gap back-filled, counts exact); offboarding.
