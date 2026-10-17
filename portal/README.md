# Multi-tenant mode: single sign-on, a Deephaven server per user

```
browser ─▶ traefik :8000 ─┬─ dh.localhost           ─▶ portal         ┐ every request: forward-auth
                          ├─ <user>.dh.localhost    ─▶ dh-<user>      ┘ (oauth2-proxy; servers: owner check)
                          ├─ auth.dh.localhost      ─▶ oauth2-proxy ─OIDC─▶ Keycloak / Okta / ...
                          └─ keycloak.dh.localhost  ─▶ keycloak (bundled IdP, + Postgres)
portal ─Docker API─▶ dh-<user> (Deephaven + qdb plugin) ─token─▶ QuestDB (ACL)  push :9010, QWP/REST :9000
```

- **Sign-in** is OIDC through oauth2-proxy and Traefik forward-auth, in front of the portal *and*
  every user's server. A server URL opens only for its owner (and admins) while signed in;
  anyone else gets 403.
- **Groups decide data access.** IdP groups named `qdb-<group>` become QuestDB groups (`qdb-quant`
  → `group:quant` in `conf/acl.conf`), are written into the user's short-lived QuestDB token, and
  re-issued when they change. Users without any `qdb-*` group get a "no access" page.
- **One container per user** (`dh-<user>`), created on first sign-in: memory/CPU by group
  (`PORTAL_GROUP_LIMITS`, capped at the host's), notebooks in the volume `dhdata-<user>`, the repo
  notebooks read-only at `notebooks/shared`, a pre-shared key for Deephaven's own login (the
  portal's link carries it).
- **QuestDB enforces it**, not Deephaven: REST, QWP and the push gateway check every read
  against `conf/acl.conf` (tables, views, columns; edits apply within a second; live streams on a
  revoked grant end within 5 s).
- **Lifecycle**: tokens refresh while the user is active; a server whose owner has not been seen
  for `PORTAL_SESSION_HOURS` (12) stops; `sso-user.sh disable` ends sessions and stops the server
  at once; oauth2-proxy re-checks every browser session with the IdP every 5 minutes.

## Run

```bash
portal/setup.sh                      # secrets in .env, images, start, first admin user
open http://dh.localhost:8000        # sign in -> your server at http://<you>.dh.localhost:8000
portal/sso-user.sh add alice quant   # more users: <user> <group,group> [email]
portal/sso-user.sh disable alice     # offboard
make tenants-up / make tenants-down  # later starts and stops
```

- Grants: `conf/acl.conf` (`group:quant select *`, `group:research select trades`, ...).
- Keycloak admin console: `http://keycloak.dh.localhost:8000/admin` (user `admin`,
  `KEYCLOAK_ADMIN_PASSWORD` in `.env`). Users created there need email, first and last name, and
  `qdb-*` groups.
- QuestDB console: `http://localhost:9000` (user `admin`, `QDB_ADMIN_PASSWORD`).
- `*.localhost` resolves to this machine in Chrome and Firefox without DNS (Safari may need
  `/etc/hosts` entries).
- Sign-out ends the portal session, then Keycloak asks "Do you want to log out?"; confirming ends
  the single sign-on session too.

## Okta (or any OIDC provider) instead of Keycloak

1. Okta: create an OIDC **Web** app; sign-in redirect `https://auth.dh.example.com/oauth2/callback`,
   sign-out redirect `https://dh.example.com/`; add a **groups claim** to the ID token (filter:
   starts with `qdb-`); create the groups `qdb-admin`, `qdb-quant`, ... and assign people.
2. `.env`:
   ```
   COMPOSE_PROFILES=                        # no bundled Keycloak
   QDB_OIDC_ISSUER_URL=https://<org>.okta.com/oauth2/default
   QDB_OIDC_SKIP_DISCOVERY=false
   QDB_OIDC_CLIENT_ID=<client id>
   QDB_OIDC_CLIENT_SECRET=<client secret>
   QDB_OIDC_LOGOUT_URL=                     # empty: portal sign-out only (or Okta's end-session URL)
   QDB_OIDC_USER_CLAIM=preferred_username
   ```
3. User names must be valid server names (lower case letters, digits, `_ . -`): Okta's
   `preferred_username` is the login (an email), so map a short-name claim in Okta and point
   `QDB_OIDC_USER_CLAIM` at it.
4. Offboarding: deactivate in Okta; their browser loses access within 5 minutes, and the server
   stops after `PORTAL_SESSION_HOURS`, or at once with the admin's **Stop** in the portal.

## Your own domain and TLS

1. Wildcard DNS: `*.dh.example.com` and `dh.example.com` → this host.
2. `.env`: `PORTAL_DOMAIN=dh.example.com`, `PORTAL_SCHEME=https`, `PORTAL_PROXY_PORT=`,
   `QDB_PORTAL_URL=https://dh.example.com`, `QDB_AUTH_URL=https://auth.dh.example.com`,
   `QDB_SSO_URL=https://keycloak.dh.example.com`, `QDB_OIDC_ISSUER_URL=https://keycloak.dh.example.com/realms/qdb`,
   `QDB_OIDC_LOGOUT_URL=https://keycloak.dh.example.com/realms/qdb/protocol/openid-connect/logout`,
   `QDB_COOKIE_SECURE=true`, `QDB_SSO_SSL_REQUIRED=all`, `PORTAL_TRAEFIK_ENTRYPOINT=websecure`,
   `PORTAL_TRAEFIK_CERTRESOLVER=le`.
3. Traefik: add a `websecure` entry point on 443 and a Let's Encrypt resolver `le`
   (`docker-compose.tenants.yml`, `traefik.command`).
4. Keycloak imports the realm once: on an existing install, update the client's redirect URIs
   and the realms' "Require SSL" in the admin console.

## Security notes

- Traefik, the portal and `sso-user.sh` use the Docker socket: treat them as root on the host.
- The portal trusts identity headers only with Traefik's secret (`PORTAL_PROXY_SECRET`): requests
  from inside the Docker network (a user's notebook) without it get 403, and the secret is
  stripped before requests reach user servers. Clients' own `X-Auth-Request-*` headers are
  dropped before forward-auth.
- Never publish QuestDB's 9000 / 9010 / 8812 beyond the host; users reach data only through
  their server's token.
- oauth2-proxy keeps sessions in a cookie: a copied cookie stays valid until its next
  5-minute refresh with the IdP.
- Postgres wire (8812) is admin-only in this mode; notebooks use QWP and the push gateway.
- Without an IdP, `PORTAL_AUTH=local` runs the portal with its own users file (PBKDF2 passwords,
  `portal.py hash-password`), e.g. for a single-host trial; the compose setup uses SSO.

## Tested (2026-10-17, stand-in images built from the same releases)

Sign-in via Keycloak (users in `qdb-quant`, `qdb-research`, `qdb-marketing`, `qdb-admin`, none):
own server opens, others' 403, admin opens all, no-group user gets "no access"; per-group QuestDB
reads inside the servers (quant all, research `trades` only, marketing nothing); forged identity
headers ignored from outside and refused from inside the Docker network; group added in
Keycloak → new token in the running server; `disable` → sign-in refused, server stopped;
sign-out ends access. Scripts: `portal/test/`.
