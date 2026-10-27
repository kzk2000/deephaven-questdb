# Multi-tenant mode: single sign-on, a Deephaven server per user

The current custom images are `questdb-pubsub:10.1.0` and `deephaven-qdb:42.7`.
See [current architecture and validation](../docs/CURRENT_STATUS.md) for the complete
stack and known gaps. The [local review deployment](../docs/CURRENT_STATUS.md#current-local-deployment)
uses separate Compose overrides; the commands here describe a normal installation.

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
make tenants-up                     # later start
make tenants-down                   # stop services and remove personal containers; retain volumes
```

- Grants: `conf/acl.conf` (`group:quant select *`, `group:research select trades`, ...).
- Keycloak admin console: `http://keycloak.dh.localhost:8000/admin` (user `admin`,
  `KEYCLOAK_ADMIN_PASSWORD` in `.env`). Users created there need email, first and last name, and
  `qdb-*` groups.
- QuestDB console: `http://localhost:9000` (user `admin`, `QDB_ADMIN_PASSWORD`).
  Tenant ports 9000, 8812 and 9010 bind to localhost; TCP ILP is disabled.
  A user named `admin` authenticated by JWT still needs the admin group.
- Wait for the portal and Keycloak to finish starting before signing in. A brief
  404/502 during startup is not a successful readiness check; inspect Compose
  health and logs, then refresh. If it persists, check Traefik routing and the IdP.
- Existing push connections recheck grants but can outlive token expiry; reconnect
  requires valid credentials. Browser logout alone is not a data-stream revocation mechanism.
- `*.localhost` resolves to this machine in Chrome and Firefox without DNS (Safari may need
  `/etc/hosts` entries).
- Sign-out ends the portal session, then Keycloak asks "Do you want to log out?"; confirming ends
  the single sign-on session too.

## Shared notebooks

The File Explorer's `notebooks/shared/` directory is a read-only mount of the
repository scripts. It contains five main entry points:

- `perps_dashboard.py`: liquidity, prices, basis and flow.
- `ingest_dashboard.py`: worker health and ingestion metrics.
- `trades_live_java.py`: recent trades through Java push.
- `orderbooks_live_via_questdb_wal.py`: paged live order books.
- `trades_chart_live.py`: TradingView charts.

`examples/` contains static snapshots and alternate trade-table demos. `lib/`
contains support modules, available by their existing import names (`qdb`,
`qdb_java`, `qdb_hybrid`, etc.). Run a dashboard from the File Explorer or with:

```python
exec(open('/data/storage/notebooks/shared/perps_dashboard.py').read())
```

Save your own scripts outside `shared/`; they live in `dhdata-<user>`. Refresh the
File Explorer after repository updates, and reopen relocated example files.
Restarting a server preserves files but loses the live session's variables.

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

## Claude: chat in the portal, and Claude Desktop / claude.ai / Claude Code over MCP

Users rarely write Deephaven code by hand; Claude does it for them, acting as that user (their server,
their notebooks, their QuestDB grants). The Deephaven Code Studio has no assistant of its own, so it lives
in the portal. One tool registry (`tools.py`) serves both entry points:

| Tool | What it does |
|---|---|
| `server_status`, `server_control` | state of the user's server; start / restart / stop |
| `notebook_list/read/write/edit/history/restore/delete` | files under `notebooks/` (Docker archive API: works with the server stopped); every write keeps the previous version (`.qdb-history`, 30 per file); `shared/` is read-only |
| `run_code`, `run_notebook`, `run_result` | run Python in the user's live Deephaven session (pydeephaven, PSK): value of the last expression, created/changed variables, clean tracebacks; long runs return a run id |
| `list_variables`, `peek_table` | what the session holds; first rows / schema of a table |
| `questdb_tables`, `questdb_query` | read-only SQL with the user's own short-lived QuestDB token (grants apply) |

- **Portal chat** (`/chat`, needs `PORTAL_ANTHROPIC_API_KEY`): conversations per user, streamed replies,
  tool cards, and the tables / figures / `deephaven.ui` components Claude creates embedded live next to
  the conversation (Deephaven's iframe embed, authenticated with the user's PSK). Models:
  `PORTAL_CLAUDE_MODELS` (first = default); `PORTAL_CHAT_DAILY_TOKENS` per user per day (cache reads count 1/10).
- **MCP** (`https://mcp.<domain>/mcp`, port 8081, `PORTAL_MCP=true`): Streamable HTTP, OAuth 2.1 with the
  portal as authorization server (dynamic client registration and client metadata documents, PKCE S256,
  refresh-token rotation with reuse detection). Users sign in at `/oauth/authorize` behind the normal
  single sign-on and approve the client. `/connect` shows the URL, the Claude Code command
  (`claude mcp add --transport http deephaven https://mcp.<domain>/mcp`), personal access tokens for
  header-only clients, and every connected app with a Revoke button. claude.ai / Claude Desktop connectors
  are called from Anthropic's cloud, so `mcp.<domain>` must be reachable from the internet over HTTPS;
  Claude Code works on the local network.
- MCP calls use the groups seen at the user's last portal sign-in; after `PORTAL_MCP_STALE_DAYS` (7)
  without one they are refused until the user signs in again. `sso-user.sh disable` revokes every grant
  at once (`POST /internal/offboard`, accepted only from inside the portal container) and stops the server.
- Not exposed: other users' servers or files, admin actions, QuestDB writes. Code Claude runs has the same
  power as code the user types in the Code Studio (the user's own container and grants), and every tool call
  is logged (`tool <chat|mcp> <user> <tool> ...`).
- Tests: `python3 portal/test/test_claude.py` (OAuth, MCP protocol, tools, chat; no Docker).

## Published apps (persistent queries for Community)

A user (or Claude, `app_publish`) publishes a notebook as an always-on app; viewers open it as a live page.

- Publish freezes the notebook (+ `include`d helper files) as version N under `PORTAL_APPS_DIR` and starts
  `app-<name>` from the user-server image in Application Mode (`-Ddeephaven.application.dir=/qdb-app`) with
  `-Ddeephaven.console.disable=true`: the interactive console is disabled and viewers
  use the published objects. This setting is not a complete security audit of every RPC.
  The notebook's top-level tables, figures and deephaven.ui components (or the listed `fields`) become
  application fields and query-scope variables. Success or the traceback is written to
  `/tmp/qdb-app/status.json` in the app and shown to the owner (and to Claude, which can fix and republish).
- Viewers: owner, admins, and `group:<g>` / `user:<u>` / `all` (every signed-in user). Traefik routes
  `app-<name>.<domain>` through the server middleware chain; `portal:/authz` checks the viewer list.
  `/apps` is the catalog (open, restart/stop, logs, version picker = rollback, viewers, delete, publish form);
  `/apps/<name>` the full-screen viewer (one tab per object, shareable `?view=`). User names starting
  with `app-` are refused (host-name clash).
- An app reads QuestDB as its owner (token with the owner's current groups, refreshed by the sweep). It is
  stopped when the owner loses access: no `qdb-*` group, `sso-user.sh disable`, or no portal sign-in for
  `PORTAL_APPS_STALE_DAYS` (30); it restarts at the owner's next sign-in. Choose viewers accordingly: they
  see what the owner's grants allow the app to show.
- Changing the viewer list stops/redeploys a running app with a new shared key.
  Group changes and offboarding rotate the keys of other running apps too, because
  old keys are not tracked per recipient. Expect a brief interruption; a failed
  redeployment leaves the stopped app stopped. These paths have focused unit
  coverage; full runtime revocation testing remains outstanding.
- From another user's notebook: `from qdb_apps import published; t = published("btc-desk", "positions")`
  (Barrage subscription; the portal's `/internal/apps/connect` checks the caller's server token and the
  viewer list). Tables only; figures and ui components are opened from the app page.
- Limits: `PORTAL_APPS_PER_USER` (5), `PORTAL_APP_MEM` (4g) / `PORTAL_APP_CPUS` (1), capped at the owner's
  group limits and the host; `PORTAL_APPS_GROUPS` restricts who may publish (default everyone);
  `PORTAL_APPS=false` turns the feature off (the app tools disappear from the chat and MCP).
- Claude tools: `app_list`, `app_publish`, `app_status`, `app_logs`, `app_control` (start/stop/restart/rollback),
  `app_settings`, `app_delete`.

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
