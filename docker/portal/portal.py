#!/usr/bin/env python3
"""Multi-tenant entry point: log in, get your own Deephaven server.

    browser --login--> portal --Docker API--> dh-<user> container (Deephaven + qdb plugin)
                          |                         |
                          +-- QuestDB token ------->+--> QuestDB (pub/sub 9010, QWP/REST 9000)

* Who the user is comes from either
  - PORTAL_AUTH=proxy (docker-compose.tenants.yml): single sign-on. Traefik forward-auth through
    oauth2-proxy (OIDC: Keycloak, Okta, ...) puts the user and their IdP groups in request headers;
    the portal trusts them only with Traefik's shared secret header. IdP groups named
    ``<PORTAL_GROUP_PREFIX><group>`` (``qdb-quant``) become QuestDB groups (``quant``). The same
    chain guards every user's server: only its owner (and admins) get through (``/authz``).
  - PORTAL_AUTH=local: a users file (format: see ``Users``) with PBKDF2-hashed passwords
    (``portal.py hash-password``), for running without an identity provider.
* Each user gets one container, created on first login and reused afterwards: a pre-shared key
  (PSK) protects the Deephaven UI, notebooks persist in a per-user volume, memory/CPU are capped.
* The portal mints a short-lived QuestDB token (HS256 JWT: sub = user, groups = the user's
  groups) and writes it into the container at /run/qdb/token, refreshing it before expiry while
  the user is active. QuestDB's grants decide what the user can read; the token is the only
  credential the container gets.
* A reaper stops servers whose owner has not logged in for PORTAL_SESSION_HOURS, and stops a
  removed user's server at once (their token is no longer refreshed). A push stream already
  established is re-authorized against the grants every 5 s and ends with "token expired" when
  its token's exp passes (the Deephaven plugin resubscribes with the refreshed token file).

Standard library only. Configuration: environment variables, see ``Config``.
"""

import sys
import threading
from http.server import ThreadingHTTPServer

from app import App
from auth import hash_password, mint_jwt
from config import Config, _env
from handler import Handler
from mcp_http import McpHandler


def main(argv):
    if len(argv) > 1 and argv[1] == "hash-password":
        import getpass

        pw = argv[2] if len(argv) > 2 else getpass.getpass("password: ")
        print(hash_password(pw))
        return
    if len(argv) > 1 and argv[1] == "mint":
        # portal.py mint <principal> [group,group] [days]  -- service-account token (e.g. ingest)
        secret = (_env("QDB_JWT_SECRET") or "").encode()
        if len(secret) < 16:
            sys.exit("QDB_JWT_SECRET not set")
        groups = [g for g in (argv[3] if len(argv) > 3 else "").split(",") if g]
        days = float(argv[4]) if len(argv) > 4 else 365
        print(mint_jwt(secret, argv[2], groups, days * 86400)[0])
        return
    cfg = Config()
    app = App(cfg)
    Handler.app = app
    threading.Thread(target=app.reaper, daemon=True, name="reaper").start()
    if cfg.mcp_enabled:
        McpHandler.app = app
        msrv = ThreadingHTTPServer(("0.0.0.0", cfg.mcp_port), McpHandler)
        threading.Thread(target=msrv.serve_forever, daemon=True, name="mcp").start()
        print(
            f"MCP on :{cfg.mcp_port} ({cfg.mcp_url}/mcp), chat {'on' if app.chat.enabled else 'off'}",
            flush=True,
        )
    srv = ThreadingHTTPServer(("0.0.0.0", cfg.port), Handler)
    who = "single sign-on via proxy headers" if cfg.auth == "proxy" else f"users {cfg.users_file}"
    print(f"portal on :{cfg.port} (image {cfg.image}, network {cfg.network}, {who})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main(sys.argv)
