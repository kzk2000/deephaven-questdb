"""Portal configuration: environment variables (or ``<NAME>_FILE`` secrets) read once at start."""

import os
import re
import sys
import urllib.parse


def _env(name, default=None):
    v = os.environ.get(name)
    if v is None or v == "":
        f = os.environ.get(name + "_FILE")
        if f:
            with open(f) as fh:
                return fh.read().strip()
        return default
    return v


class Config:
    def __init__(self):
        self.port = int(_env("PORTAL_PORT", "8080"))
        self.secret = (_env("PORTAL_SECRET") or "").encode()
        self.jwt_secret = (_env("QDB_JWT_SECRET") or "").encode()
        self.users_file = _env("PORTAL_USERS_FILE", "/etc/portal/users.conf")
        self.state_file = _env("PORTAL_STATE_FILE", "/var/lib/portal/state.json")
        self.image = _env("PORTAL_DH_IMAGE", "deephaven-qdb:43.1")
        self.network = _env("PORTAL_NETWORK", "quest_ntw")
        # How browsers reach a user's server:
        #   subdomain: https://<user>.<PORTAL_DOMAIN>/  via Traefik (docker labels; one entry point, TLS-able)
        #   port:      http://<PORTAL_PUBLIC_HOST>:<random host port>/  (no proxy; for a quick single-host test)
        self.routing = _env("PORTAL_ROUTING", "subdomain")
        self.domain = _env(
            "PORTAL_DOMAIN", "dh.localhost"
        )  # *.localhost resolves to 127.0.0.1 in browsers
        self.scheme = _env("PORTAL_SCHEME", "http")
        self.proxy_port = _env("PORTAL_PROXY_PORT", "8000")  # shown in URLs; "" for 80/443
        self.traefik_entrypoint = _env("PORTAL_TRAEFIK_ENTRYPOINT", "web")
        self.traefik_certresolver = _env("PORTAL_TRAEFIK_CERTRESOLVER")  # set for https
        self.public_host = _env(
            "PORTAL_PUBLIC_HOST"
        )  # port routing: host name users reach the servers at
        self.bind_ip = _env("PORTAL_BIND_IP", "0.0.0.0")
        self.shared_notebooks = _env("PORTAL_SHARED_NOTEBOOKS")  # host path, mounted read-only
        # host path of the repo's config/ (feeds.yaml, exchanges/): mounted read-only at /config
        # in every user server and published app, where lib/feeds_config.py reads it
        self.config_dir = _env("PORTAL_CONFIG_DIR")
        self.pids_limit = int(_env("PORTAL_PIDS_LIMIT", "1024"))  # per user / app container
        self.token_ttl = int(_env("PORTAL_TOKEN_TTL_SECONDS", "3600"))
        self.session_hours = float(_env("PORTAL_SESSION_HOURS", "12"))
        self.default_mem = _env("PORTAL_DEFAULT_MEM", "8g")
        self.default_cpus = float(_env("PORTAL_DEFAULT_CPUS", "2"))
        self.dh_opts = _env("PORTAL_DH_OPTS", "")
        self.questdb_host = _env("PORTAL_QUESTDB_HOST", "questdb")
        self.docker_socket = _env("DOCKER_SOCKET", "/var/run/docker.sock")
        self.secure_cookies = _env("PORTAL_SECURE_COOKIES", "false").lower() == "true"
        self.auth = _env("PORTAL_AUTH", "local")
        self.proxy_secret = _env("PORTAL_PROXY_SECRET", "")
        self.group_prefix = _env("PORTAL_GROUP_PREFIX", "qdb-")
        # "quant=16g:4,research=8g:2": a user gets the largest memory and CPU of their groups
        self.group_limits = {}
        for item in filter(None, (_env("PORTAL_GROUP_LIMITS", "") or "").split(",")):
            g, _, lim = item.strip().partition("=")
            mem, _, cpus = lim.partition(":")
            self.group_limits[g.strip()] = (
                mem.strip() or self.default_mem,
                float(cpus or self.default_cpus),
            )
        # sign-out: oauth2-proxy's session, then (if set) the IdP's end-session endpoint
        public = _env("PORTAL_PUBLIC_URL", "")
        auth_url = _env("PORTAL_AUTH_URL", "")
        idp_logout = _env("PORTAL_IDP_LOGOUT_URL", "")
        back = public + "/" if public else "/"
        if idp_logout:
            back = (
                idp_logout
                + "?"
                + urllib.parse.urlencode(
                    {
                        "client_id": _env("PORTAL_IDP_CLIENT_ID", ""),
                        "post_logout_redirect_uri": public + "/",
                    }
                )
            )
        self.logout_url = _env("PORTAL_LOGOUT_URL") or (
            f"{auth_url}/oauth2/sign_out?rd={urllib.parse.quote(back, safe='')}"
        )
        port_part = f":{self.proxy_port}" if self.proxy_port else ""
        self.public_url = (public or f"{self.scheme}://{self.domain}{port_part}").rstrip("/")
        # Claude: chat in the portal (needs an API key) and the MCP endpoint (OAuth for Claude apps)
        self.anthropic_key = _env("PORTAL_ANTHROPIC_API_KEY", "")
        self.anthropic_url = _env("PORTAL_ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        self.claude_models = [
            m.strip()
            for m in (
                _env("PORTAL_CLAUDE_MODELS", "claude-sonnet-5-5,claude-opus-5-5,claude-haiku-5-5")
                or ""
            ).split(",")
            if m.strip()
        ]
        self.chat_daily_tokens = int(_env("PORTAL_CHAT_DAILY_TOKENS", "3000000"))
        self.chat_dir = _env("PORTAL_CHAT_DIR", "/var/lib/portal/chats")
        self.mcp_enabled = _env("PORTAL_MCP", "true").lower() == "true"
        self.mcp_port = int(_env("PORTAL_MCP_PORT", "8081"))
        self.mcp_url = (
            _env("PORTAL_MCP_URL") or f"{self.scheme}://mcp.{self.domain}{port_part}"
        ).rstrip("/")
        self.oauth_file = _env("PORTAL_OAUTH_FILE", "/var/lib/portal/oauth.json")
        # MCP clients act with the groups the user had at their last portal sign-in; older than this,
        # they must sign in again (the portal learns group changes and offboarding at sign-in)
        self.mcp_stale_days = float(_env("PORTAL_MCP_STALE_DAYS", "7"))
        # published apps (always-on notebooks shared as live pages)
        self.apps_enabled = _env("PORTAL_APPS", "true").lower() == "true"
        self.apps_dir = _env("PORTAL_APPS_DIR", "/var/lib/portal/apps")
        self.app_mem = _env("PORTAL_APP_MEM", "4g")
        self.app_cpus = float(_env("PORTAL_APP_CPUS", "1"))
        self.apps_per_user = int(_env("PORTAL_APPS_PER_USER", "5"))
        self.apps_groups = [
            g for g in (_env("PORTAL_APPS_GROUPS", "") or "").split(",") if g
        ]  # who may publish
        self.apps_stale_days = float(_env("PORTAL_APPS_STALE_DAYS", "30"))
        # QuestDB grants: the hand-written file (read-only here) and the generated one for apps
        # (`group:app-<name> select <table>`, read by QuestDB next to it)
        self.acl_file = _env("PORTAL_ACL_FILE", "/etc/qdb-acl/acl.conf")
        self.apps_acl_file = _env("PORTAL_APPS_ACL_FILE", "/var/lib/portal-acl/acl.apps.conf")
        # Traefik middlewares in front of every user's server (proxy mode: the forward-auth chain)
        self.server_middlewares = _env("PORTAL_TRAEFIK_MIDDLEWARES", "")
        if self.auth not in ("local", "proxy"):
            sys.exit("PORTAL_AUTH must be local or proxy")
        if self.auth == "proxy" and len(self.proxy_secret) < 16:
            sys.exit(
                "PORTAL_AUTH=proxy needs PORTAL_PROXY_SECRET (16+ characters, the same value Traefik sends)"
            )
        if len(self.secret) < 16 or len(self.jwt_secret) < 16:
            sys.exit(
                "PORTAL_SECRET and QDB_JWT_SECRET must be set (16+ characters); run docker/portal/setup.sh"
            )

    def origin_of(self, host):
        """Browser origin of a Traefik-routed host (scheme and the proxy's port)."""
        port = f":{self.proxy_port}" if self.proxy_port else ""
        return f"{self.scheme}://{host}{port}"


def mem_bytes(s):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmgt]?)b?", s.strip().lower())
    if not m:
        raise ValueError(f"bad memory size {s!r}")
    return int(float(m.group(1)) * 1024 ** "_kmgt".index(m.group(2) or "_"))
