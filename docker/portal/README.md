# Multi-tenant mode: single sign-on, a Deephaven server per user

The tenant stack replaces the base stack: the same QuestDB and ingest, with sign-in, access control and one
Deephaven container per user in place of the shared anonymous server
([architecture](../../docs/architecture.md#base-and-tenant-modes)).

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
docker/portal/setup.sh                      # secrets in .env, images, start, first admin user
open http://dh.localhost:8000        # sign in -> your server at http://<you>.dh.localhost:8000
docker/portal/sso-user.sh add alice quant   # more users: <user> <group,group> [email]
docker/portal/sso-user.sh disable alice     # offboard (exits 1 if the portal could not be reached; run it again)
make tenants-up                     # later start
make tenants-down                   # stop all deployments from this checkout; retain volumes
```

- The tenant stack and the main stack cannot run together: both use the subnet 100.223.1.0/24 (and host ports 9000, 8812, 9010). `setup.sh` and `make tenants-up` run `preflight.sh` first and stop with "stop the main stack first: make down" instead of failing with "Pool overlaps". They never stop the main stack for you.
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

The File Explorer's `notebooks/shared/` directory is a read-only mount of the repository's notebooks
([list](../../data/deephaven/notebooks/README.txt), [guide](../../docs/notebooks.md)); `lib/` modules are
importable by name (`qdb`, `qdb_live`, `qdb_feed`, ...). Run a dashboard from the File Explorer or with:

```python
exec(open('/data/storage/notebooks/shared/perps_dashboard.py').read())
```

Save your own scripts outside `shared/`; they live in the volume `dhdata-<user>`. Restarting a server keeps the
files but loses the live session's variables.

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
  at once (`POST /internal/offboard`, accepted only from inside the portal container) and stops the server. It also leaves a marker (`offboarded_at` in the portal state, kept across restarts):
  requests that still carry the leaver's old session (oauth2-proxy accepts it for minutes) get a 403 page and
  restore no groups, apps or tokens. `sso-user.sh add <user> <groups>` is the way back in: it re-enables the
  Keycloak user and clears the marker (`POST /internal/reenable?user=x`, loopback only). Re-enabling the user
  only in the Keycloak console leaves the marker, so that user stays refused until `add` or that endpoint runs.
  The marker is set only by an explicit offboard, never by missing or changed IdP groups.
- Code tools: at most 2 runs per user are in flight (running or queued) in the shared pool, so one stuck
  run cannot starve other users; further calls answer at once with an error. `timeout_seconds` is clamped to 600.
- Not exposed: other users' servers or files, admin actions, QuestDB writes. Code Claude runs has the same
  power as code the user types in the Code Studio (the user's own container and grants), and every tool call
  is logged with its outcome (`tool <chat|mcp> <user> <tool> ... -> ok|error|unknown-tool|bad-arguments|exception ...`, arguments cut to 80 characters).
- Bad input to the portal's JSON endpoints returns 400.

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
- An app reads QuestDB under its own identity `app-<name>`, never with the owner's token (`grants.py`,
  `apps._scope_tables`): its JWT has the single group `app-<name>`, and the portal writes
  `group:app-<name> select <table>` lines into `PORTAL_APPS_ACL_FILE` (default `/var/lib/portal-acl/acl.apps.conf`, its own `portal-acl` volume: rw in the portal, ro in QuestDB, so QuestDB never sees the rest of the portal state;
  QuestDB reads it next to `acl.conf`: `QDB_ACL_GRANTS_FILE` takes a comma separated list, the second file may
  be missing). The tables are `app_publish(tables=[...])` or, when omitted, the ones the notebook source names;
  a table the owner may not read refuses the publish, column grants carry over, and the sweep drops a table the
  owner lost. The app's group carries a generation (`app-<name>.g<stamp>`), so a re-published name never reuses the grants of a deleted app. Versions stored before this feature have no `tables`: the sweep detects them from the stored source once (log line `tables detected`); an app with none is flagged "republish with tables=" in the catalog. Tables used only inside shared libraries are not detected (the publish result lists what was, and warns when empty): pass `tables`. An app using another app (`qdb_apps.published`) is treated as its owner for viewing. An app has no insert and no admin grant. The token is refreshed by the sweep. The app stops when
  the owner loses access: no `qdb-*` group, `sso-user.sh disable`, or no portal sign-in for
  `PORTAL_APPS_STALE_DAYS` (30); it restarts at the owner's next sign-in. Remaining risk: a viewer holds the
  app's Deephaven key, and `console.disable` is not a complete sandbox, so a determined viewer may run code in
  the app container and read its token: they then get exactly the app's tables (a published app's data is by
  definition visible to its viewers), not the owner's other data. Tables an app reads must be declared or named
  in the notebook (a table built by string concatenation is not detected: pass `tables`).
- Changing the viewer list stops/redeploys a running app with a new shared key.
  A group change rotates only the apps whose viewer access that user lost (viewable under the old groups,
  not under the new; previews and the user's own apps excluded); a first sign-in, or gaining groups,
  rotates nothing. Offboarding rotates every app the user could view. Issued keys are not tracked per
  recipient, hence the rotation. Group-change rotation runs in a background thread (marked `rotate_pending`
  in `apps.json`, so the sweep finishes it after a restart or a failed stop) and never fails the sign-in;
  offboarding rotates synchronously, always stops the user's server and reports failed rotations. A failed
  redeployment leaves the app stopped. Unit tests cover this; full runtime revocation testing remains
  outstanding.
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
  5-minute refresh with the IdP. The cookie (`_qdb_sso`, domain `.<PORTAL_DOMAIN>`) has to reach
  Traefik on every host for forward-auth, so its domain cannot be narrowed; the Traefik middleware
  `qdb-nocookie` drops the whole `Cookie` header after the checks, so user servers and apps (which
  run owner code) never see it (Deephaven logs in with the PSK, not cookies). User and app
  containers also run with `CapDrop ALL` plus a few file/process capabilities (no `NET_RAW`) and
  `no-new-privileges` (`dockerapi.CONTAINER_CAPS`); existing containers pick this up when recreated.
- Server host names are injective (`containers.host_label`): names of `[a-z0-9-]` are used as is, any
  name with `.` or `_` becomes `<name>--<16 hex of sha256>`, so `a.b`, `a_b` and `a-b` have separate
  servers (hosts of such users changed from the earlier `a-b` form). Users `app-*` and reserved
  names are refused at sign-in.
- OAuth client-metadata documents (`oauth.fetch_metadata`) are fetched over https only, without
  redirects, from a checked public address (the connection goes to the resolved IP, certificate
  verified for the host name), at most 64 KiB and 10 s.
- Tool calls (chat and MCP) are all logged with their outcome, including errors and unknown tools.
- Postgres wire (8812) is admin-only in this mode; notebooks use QWP (:9000) and the push gateway (:9010).
- Without an IdP, `PORTAL_AUTH=local` runs the portal with its own users file (PBKDF2 passwords,
  `portal.py hash-password`), e.g. for a single-host trial; the compose setup uses SSO.

## Gotchas

- `PORTAL_AUTH=proxy` (the tenant setup): the portal trusts `X-Auth-Request-*` headers only when the request carries
  Traefik's `X-Qdb-Proxy-Secret`. Traefik >= 3.6 routes `dh.<domain>` (portal), `<user>.<domain>` (user servers),
  `auth.<domain>` (oauth2-proxy) and `keycloak.<domain>` (bundled IdP, profile `keycloak`, Postgres); every portal and
  server request passes forward-auth (servers also `portal:/authz`: owner or admin only); the MCP endpoint is
  `mcp.<domain>` (port 8081). The portal writes and refreshes each user's QuestDB token at `/run/qdb/token` in the
  user container (`QDB_TOKEN_FILE`).
- Keycloak's "external" SSL policy refuses this stack's 100.223.1.0/24 subnet: setup sets `none` for http and `all`
  behind TLS. Keycloak 26 requires email, first and last name (`sso-user.sh` sets them). The realm is imported only
  on the first start (update redirect URIs by hand afterwards).
- Pinned versions: `PYDEEPHAVEN_VERSION` in `docker/portal/Dockerfile`, the IDE patch in `docker/portal/ide-patch/`.

## Environment variables of the portal

The portal reads `PORTAL_*` from its container environment (`docker/portal/config.py` has every variable and its
default). `docker-compose.tenants.yml` forwards the variables of the first table from the shell or `.env` (`setup.sh`
writes the secrets); the second table lists variables that are read but not forwarded: they keep their default
until you add an `environment:` line for them to the `portal` service.

Set in `.env` (forwarded by `docker-compose.tenants.yml`):

| Variable | Default | Meaning |
|---|---|---|
| `PORTAL_DOMAIN`, `PORTAL_SCHEME`, `PORTAL_PROXY_PORT` | `dh.localhost`, `http`, `8000` | Public host name, scheme and port shown in URLs ([own domain and TLS](#your-own-domain-and-tls)) |
| `PORTAL_TRAEFIK_ENTRYPOINT`, `PORTAL_TRAEFIK_CERTRESOLVER` | `web`, empty | Traefik entry point and certificate resolver (HTTPS) |
| `PORTAL_SECRET`, `PORTAL_PROXY_SECRET` | from `setup.sh` | Signing secret of the portal; secret that Traefik adds so only the proxy can reach the portal |
| `PORTAL_GROUP_PREFIX`, `PORTAL_GROUP_LIMITS` | `qdb-`, `admin=8g:2,quant=16g:4,research=8g:2` | Identity-provider group prefix; memory and CPUs per group (a user gets the largest of their groups) |
| `PORTAL_DEFAULT_MEM`, `PORTAL_DEFAULT_CPUS` | `8g`, `2` | Limits of a user server without a group limit |
| `PORTAL_SESSION_HOURS` | 12 | A server whose owner was not seen for this long stops |
| `PORTAL_DH_OPTS` | empty | Extra JVM options of every user server |
| `PORTAL_ANTHROPIC_API_KEY`, `PORTAL_CLAUDE_MODELS`, `PORTAL_CHAT_DAILY_TOKENS` | empty, three Claude models, `3000000` | Chat in the portal ([Claude](#claude-chat-in-the-portal-and-claude-desktop--claudeai--claude-code-over-mcp)) |
| `PORTAL_MCP`, `PORTAL_MCP_URL`, `PORTAL_MCP_STALE_DAYS` | `true`, `mcp.<domain>`, `7` | MCP endpoint on or off, its public URL, days after which an MCP client must sign in again |
| `PORTAL_APPS`, `PORTAL_APPS_GROUPS`, `PORTAL_APPS_PER_USER`, `PORTAL_APP_MEM`, `PORTAL_APP_CPUS`, `PORTAL_APPS_STALE_DAYS` | `true`, empty (everyone), `5`, `4g`, `1`, `30` | [Published apps](#published-apps-persistent-queries-for-community) |

Read by the code, not forwarded by the compose file:

| Variable | Default | Meaning |
|---|---|---|
| `PORTAL_SECURE_COOKIES` | `false` | `true` marks the portal's cookies `Secure`: set it for an HTTPS deployment |
| `PORTAL_QUESTDB_HOST` | `questdb` | Host of QuestDB for the portal's own REST calls (`tools_questdb.py`, read-only SQL with the user's token) and the `QDB_HOST` it sets in every user and app container (the notebook libs read it through `qdb_auth.host()`) |
| `PORTAL_PIDS_LIMIT` | 1024 | `PidsLimit` of user and app containers |
| `PORTAL_TOKEN_TTL_SECONDS` | 3600 | Lifetime of the QuestDB token a user server gets (rewritten before it expires) |
| `PORTAL_LOGOUT_URL` | oauth2-proxy sign-out, then the IdP's | Where sign-out goes; overrides the one built from `PORTAL_AUTH_URL` / `PORTAL_IDP_LOGOUT_URL` |
| `PORTAL_ANTHROPIC_BASE_URL` | `https://api.anthropic.com` | API endpoint of the chat (a gateway, for example) |
| `PORTAL_PORT`, `PORTAL_MCP_PORT`, `PORTAL_BIND_IP` | `8080`, `8081`, `0.0.0.0` | Listen ports and address inside the container (Traefik routes to them) |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | Docker API socket the portal uses for user and app containers |
| `PORTAL_VERBOSE` | unset | When set (any value), the MCP endpoint (`mcp_http.py`) writes its per-request access log lines |
| `PORTAL_USERS_FILE`, `PORTAL_STATE_FILE`, `PORTAL_OAUTH_FILE`, `PORTAL_CHAT_DIR`, `PORTAL_ACL_FILE` | `/etc/portal/users.conf`, `/var/lib/portal/{state,oauth}.json`, `/var/lib/portal/chats`, `/etc/qdb-acl/acl.conf` | File locations inside the container; they match the compose volumes, so leave them |

## Hardening

| Check | Behaviour |
| --- | --- |
| Viewer of an app reads the owner's data | denied: the app token is `app-<name>` with grants for its tables only (above) |
| Cross-site POST (a published app page on `app-x.<domain>` posting to `/apps/<n>/delete`, `/admin/stop`, ...) | 403: every portal POST needs `Sec-Fetch-Site: same-origin`, else `Origin` / `Referer` equal to `PORTAL_PUBLIC_URL`; a request with none of them is refused (scripts need `Origin:`). `/internal/offboard` (loopback) is exempt; MCP/OAuth on port 8081 are bearer-token APIs, no cookie |
| Negative / oversized Content-Length | 413 before any read: portal forms 64 KiB, JSON 1 MiB, MCP 4 MiB (`httputil`); sockets time out (portal 120 s, MCP 30 s) |
| Fork bombs | user and app containers have `PidsLimit` (`PORTAL_PIDS_LIMIT`, 1024) |
| `/oauth/register` flooding | 10 registrations per source address per hour (429; address = last `X-Forwarded-For` entry), unused registrations expire after 1 h |
| `sso-user.sh` user name | validated (`^[a-z][a-z0-9_.-]{0,31}$`) and passed to Python as argv |

Not changed, accepted: tenant containers share `quest_ntw` with QuestDB, Keycloak and the portal (a user's code can reach
their ports; QuestDB needs a token, the portal needs Traefik's secret; per-tenant networks would break Traefik routing
and the push gateway). A user disabled in the IdP only (not through `sso-user.sh disable`) keeps MCP access for up to
`PORTAL_MCP_STALE_DAYS` (7) and apps up to `PORTAL_APPS_STALE_DAYS` (30) until the sweep notices; use `sso-user.sh disable`,
which offboards at once. The IDE link carries the server key as `/ide/?psk=` (also in browser history; the patch has no
header path): it is per server, rotated on restart (a stopped server is recreated when it starts), kept out of the portal log, and the page sends `Referrer-Policy: no-referrer`.

## Tests

- Unit tests, no Docker: `python -m unittest discover -s docker/portal/test` (`test_preview` needs
  `npm ci && npm run build` in `frontend/` first; `test_claude.py` covers OAuth, the MCP protocol, tools and chat).
- Against a running tenant stack: `test/spoof_checks.sh <user>` (header spoofing, exits 1 on any failure) and
  `test/e2e_sso.py` (browser sign-in). The access matrix to re-check after an upgrade: own server opens, others'
  403, admin opens all, a user without a `qdb-*` group gets "no access"; per-group QuestDB reads inside the servers;
  forged identity headers ignored from outside and refused from inside the Docker network; a group added in
  Keycloak reaches the running server as a new token; `disable` refuses sign-in and stops the server; a grant
  revoked mid-stream ends the stream; an expired token cannot reconnect.

## Data Workspace preview

The new React + TypeScript overview is available at `/preview/` behind the same
sign-in as the existing portal. It includes real workspace status and start/open
actions, an authorized app list, search, list/grid views, browser-local favorites
and recents, and light/dark themes. The existing home remains at `/`.

The portal image builds the frontend automatically. When running Python directly,
build `docker/portal/frontend` first. See [frontend setup and scope](frontend/README.md).

### Synthetic publishing walkthrough

A self-contained example is in
[`portal_publish_demo.py`](../../data/deephaven/notebooks/examples/portal_publish_demo.py).
It produces 360 fabricated observations for ALPHA/BETA/GAMMA, a three-row summary,
two charts, and a `deephaven.ui` dashboard that arranges them together. It does not
connect to QuestDB or any external feed.

1. Copy the example into your **personal** `notebooks/portal_publish_demo.py`.
2. Run `exec(open('/data/storage/notebooks/portal_publish_demo.py').read())` in
   Deephaven and open `demo_dashboard` to inspect it.
3. In the portal, choose **Manage apps → Publish a notebook**.
4. Enter a unique name such as `synthetic-market-demo`, notebook
   `portal_publish_demo.py`, title `Synthetic Market Demo`, and viewers `all`
   (all signed-in users with portal access) or a narrower group/user list.
5. Publish, wait for the app to be ready, then open it from the app catalog or the
   preview overview. Its default view is `demo_dashboard`; individual tables and
   charts also have their own tabs.
6. Save edits to the personal notebook and publish the same app name to create
   a new version. The existing app remains frozen until that publish. Publishing
   currently redeploys the app and can interrupt its viewers.

For an app you own, **Publish update** opens the publishing form with its app name,
current source notebook, title, and existing viewers prefilled. Review those values
and click **Publish** to create the next version; opening the form does not publish.

## Publish from the Deephaven IDE

Save a Python notebook in your personal File Explorer, then use its **Run**
button (the whole notebook). Open the resulting `deephaven.ui` dashboard tab and
click **Publish** in the upper-right toolbar.

The dialog attaches the notebook and dashboard automatically when the full run
recorded their association. For older tabs or objects created from the console,
choose the source notebook once in the dialog. Unsaved editor content and a
saved-source/run hash mismatch block the automatic publishing path; save and run
the notebook again. Existing app names, titles, and sharing are prefilled when
the notebook matches one of your published apps.

**Run preview** freezes the saved source and explicitly included helpers, and
executes them in a private, separate app server. The current published app stays
unchanged. When the preview is healthy and the requested dashboard exists, its
rendered output appears in the dialog. **Publish version** deploys that exact
frozen source with the chosen sharing settings. It briefly restarts the published
app; this is not a zero-downtime deployment. A failed preview cannot be promoted,
and a concurrent update to the destination app requires a new preview.

Previews are absent from the app catalog, limited to two per user, and expire
in 30 minutes. Use **Discard preview** to remove one immediately. Preview access
is restricted to its owner and administrators. Personal workspace execution state
and browser-only layout edits are not captured; the source must construct its
own dashboard layout.

The implementation lives under `docker/portal/`. See the
[version-pinned IDE patch](ide-patch/README.md) for frontend build and upgrade
requirements. The existing app catalog publishing form remains available.

## Code layout

`portal.py` is the entry point (`main`, `hash-password`, `mint`); the rest is flat modules (the Dockerfile copies `*.py`):

- `config.py` (environment), `auth.py` (JWT, passwords, users, group limits), `app.py` (the `App` object: sessions, offboarding, reaper).
- `dockerapi.py` (Docker Engine API, `CONTAINER_CAPS`), `containers.py` (host labels, Traefik labels, the create-container request, token write: shared by user servers and apps), `servers.py` (one container per user).
- `handler.py` (sign-in, home, forward-auth) with `routes_claude.py` (chat, Connect Claude, OAuth consent) and `routes_apps.py` (app pages, `/internal/apps/connect`) mixed in; `pages.py` (HTML), `apps_ui.py`, `chat_ui.py`; `mcp_http.py` (the MCP/OAuth port).
- `apps.py` (published apps), `apprunner.py` (the in-app script), `apps_tools.py` (app_* tools), `publishing.py`, `preview.py`.
- `tools.py` (tool registry and call wrapper) with `tools_run.py` (server, code), `tools_notebooks.py` + `notebooks.py` (notebook store) and `tools_questdb.py`; `chat.py`, `mcpserver.py`, `oauth.py`, `dhexec.py`.
