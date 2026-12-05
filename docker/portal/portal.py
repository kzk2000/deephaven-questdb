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
  removed user's server at once (their token is no longer refreshed). Known limit: a push stream
  already established is re-authorized against the grants every 5 s but is not ended when its
  token expires; only a reconnect needs a valid token.

Standard library only. Configuration: environment variables, see ``Config``.
"""

import base64
import hashlib
import hmac
import html
import http.client
import io
import json
import os
import re
import secrets
import socket
import sys
import tarfile
import threading
import time
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LABEL = "io.qdb.portal"
sys.path.insert(
    0, os.path.dirname(os.path.abspath(__file__))
)  # companion modules (chat, tools, ...)
import apps as apps_mod  # noqa: E402
import apps_ui  # noqa: E402
import chat as chat_mod  # noqa: E402
import chat_ui  # noqa: E402
import dhexec  # noqa: E402
import mcpserver  # noqa: E402
import oauth as oauth_mod  # noqa: E402
import preview  # noqa: E402
import publishing  # noqa: E402
import tools  # noqa: E402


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


# ------------------------------------------------------------------------------- crypto


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64url_dec(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint_jwt(secret, sub, groups, ttl):
    now = int(time.time())
    header = b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {
        "sub": sub,
        "groups": list(groups),
        "iat": now,
        "exp": now + int(ttl),
        "iss": "qdb-portal",
    }
    payload = b64url(json.dumps(claims, separators=(",", ":")).encode())
    sig = b64url(hmac.new(secret, f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}", claims["exp"]


def verify_jwt(secret, token):
    """Claims of a token minted by mint_jwt (signature and expiry checked), else None."""
    try:
        header, payload, sig = token.split(".")
        want = b64url(hmac.new(secret, f"{header}.{payload}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, want):
            return None
        claims = json.loads(b64url_dec(payload))
    except (ValueError, AttributeError):
        return None
    return (
        claims if claims.get("exp", 0) > time.time() and claims.get("iss") == "qdb-portal" else None
    )


PBKDF2_ITER = 600_000


def hash_password(pw):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ITER)
    return f"pbkdf2_sha256${PBKDF2_ITER}${b64url(salt)}${b64url(dk)}"


def check_password(pw, stored):
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), b64url_dec(salt), int(it))
        return hmac.compare_digest(got, b64url_dec(dk))
    except ValueError:
        return False


# -------------------------------------------------------------------------------- users


class User:
    def __init__(self, name, pw_hash, groups, mem, cpus):
        self.name, self.pw_hash, self.groups, self.mem, self.cpus = name, pw_hash, groups, mem, cpus

    @property
    def is_admin(self):
        return "admin" in self.groups


NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,31}$")
# host names next to the users' <user>.<domain>: nobody may be called that
RESERVED = {"auth", "keycloak", "sso", "portal", "www", "traefik", "mcp", "apps"}


# Owner code runs as root in the user and app containers: drop every capability but the few a
# root process needs to manage its own files and processes. Docker's default set also has NET_RAW
# (ARP/ICMP spoofing on the shared network), NET_BIND_SERVICE, MKNOD, SETFCAP, SETPCAP,
# SYS_CHROOT and AUDIT_WRITE, none of which Deephaven needs.
CONTAINER_CAPS = {
    "CapDrop": ["ALL"],
    "CapAdd": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID"],
    "SecurityOpt": ["no-new-privileges"],
}


def host_label(user):
    """DNS label of a user's server. Injective: a name made only of [a-z0-9-] (no '--', no trailing
    '-') is its own label; any other name (with '.' or '_', which a host cannot hold) becomes
    <name with those as '-'>--<16 hex of sha256(name)>. Every hashed label contains '--' and no
    plain one does, so a.b, a_b and a-b get three different hosts (and Traefik router names)."""
    if re.fullmatch(r"[a-z0-9-]+", user) and "--" not in user and not user.endswith("-"):
        return user
    tag = hashlib.sha256(user.encode()).hexdigest()[:16]
    return f"{re.sub(r'[^a-z0-9]+', '-', user).strip('-')}--{tag}"


def limits_for(cfg, groups):
    mems = [mem_bytes(cfg.group_limits[g][0]) for g in groups if g in cfg.group_limits]
    cpus = [cfg.group_limits[g][1] for g in groups if g in cfg.group_limits]
    mem = cfg.default_mem
    if mems:
        mem = f"{max(mems) // (1 << 20)}m"
    return mem, max(cpus) if cpus else cfg.default_cpus


class ProxyUsers:
    """Users known from the identity provider: whoever signed in, with the groups their last
    request carried (kept in the portal state, so tokens can be refreshed between visits)."""

    def __init__(self, cfg, state):
        self.cfg, self.state = cfg, state

    def map_groups(self, raw):
        p = self.cfg.group_prefix
        out = []
        for g in raw:
            g = g.strip().lstrip("/")
            if not g:
                continue
            if p:
                if not g.startswith(p):
                    continue
                g = g[len(p) :]
            if re.fullmatch(r"[A-Za-z0-9_.-]+", g) and g not in out:
                out.append(g)
        return out

    def observe(self, name, groups):
        st = self.state.setdefault(name, {})
        old = st.get("groups")  # None on a first sign-in: no earlier groups, nothing to revoke
        st["groups"] = groups
        st["last_seen"] = time.time()
        return old != groups, old

    def get(self, name):
        st = self.state.get(name)
        if not st or not st.get("groups"):
            return None
        mem, cpus = limits_for(self.cfg, st["groups"])
        return User(name, None, st["groups"], mem, cpus)


class Users:
    """users.conf: ``<user> <pbkdf2 hash> <group,group|-> [mem=8g] [cpus=2]``; re-read on change."""

    def __init__(self, path, cfg):
        self.path, self.cfg = path, cfg
        self._mtime, self._users = None, {}
        self._lock = threading.Lock()

    def all(self):
        with self._lock:
            try:
                mt = os.stat(self.path).st_mtime
            except OSError:
                return self._users
            if mt != self._mtime:
                self._users = self._parse()
                self._mtime = mt
            return self._users

    def get(self, name):
        return self.all().get(name)

    def _parse(self):
        users = {}
        with open(self.path) as f:
            for n, line in enumerate(f, 1):
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) < 2 or not NAME_RE.match(parts[0]):
                    print(
                        f"users file line {n}: ignored (expected '<user> <hash> [groups] [mem=] [cpus=]')",
                        flush=True,
                    )
                    continue
                groups = (
                    []
                    if len(parts) < 3 or parts[2] == "-"
                    else [g for g in parts[2].split(",") if g]
                )
                opts = dict(p.split("=", 1) for p in parts[3:] if "=" in p)
                users[parts[0]] = User(
                    parts[0],
                    parts[1],
                    groups,
                    opts.get("mem", self.cfg.default_mem),
                    float(opts.get("cpus", self.cfg.default_cpus)),
                )
        return users


# ------------------------------------------------------------------------------- docker


class _UnixConn(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(60)
        self.sock.connect(self._path)


class DockerError(Exception):
    def __init__(self, status, msg):
        super().__init__(f"docker {status}: {msg}")
        self.status = status


class Docker:
    """The few Docker Engine API calls the portal needs."""

    def __init__(self, socket_path):
        self.socket_path = socket_path

    def call(
        self, method, path, body=None, raw=None, ctype="application/json", ok=(200, 201, 204, 304)
    ):
        conn = _UnixConn(self.socket_path)
        try:
            data = (
                raw
                if raw is not None
                else (json.dumps(body).encode() if body is not None else None)
            )
            headers = {"Content-Type": ctype} if data is not None else {}
            conn.request(method, path, body=data, headers=headers)
            r = conn.getresponse()
            payload = r.read()
            if r.status not in ok:
                try:
                    msg = json.loads(payload).get("message", payload.decode())
                except ValueError:
                    msg = payload.decode(errors="replace")
                raise DockerError(r.status, msg)
            return (
                json.loads(payload)
                if payload and r.getheader("Content-Type", "").startswith("application/json")
                else None
            )
        finally:
            conn.close()

    def inspect(self, name):
        try:
            return self.call("GET", f"/containers/{name}/json")
        except DockerError as e:
            if e.status == 404:
                return None
            raise

    def managed(self):
        flt = urllib.parse.quote(json.dumps({"label": [f"{LABEL}.user"]}))
        return self.call("GET", f"/containers/json?all=true&filters={flt}")

    def put_file(self, name, path, content, mode=0o444):
        """Write one file into a container (works before and after start)."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            d = tarfile.TarInfo(os.path.dirname(path).lstrip("/"))
            d.type, d.mode, d.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
            tar.addfile(d)
            ti = tarfile.TarInfo(path.lstrip("/"))
            data = content.encode()
            ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
            tar.addfile(ti, io.BytesIO(data))
        self.call(
            "PUT",
            f"/containers/{name}/archive?path=/",
            raw=buf.getvalue(),
            ctype="application/x-tar",
        )

    def put_archive(self, name, dir_path, tar_bytes):
        """Extract a tar into an existing directory of a container (running or not)."""
        q = urllib.parse.quote(dir_path)
        self.call(
            "PUT", f"/containers/{name}/archive?path={q}", raw=tar_bytes, ctype="application/x-tar"
        )

    def get_archive(self, name, path, max_bytes=16 << 20):
        """A tar of one file or directory of a container. FileNotFoundError if absent."""
        with self.archive_stream(name, path) as r:
            data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"{path}: larger than {max_bytes} bytes")
        return data

    def archive_stream(self, name, path):
        """Context manager: the HTTP response streaming a tar of path (for large directories)."""
        docker = self

        class _Stream:
            def __enter__(self):
                self.conn = _UnixConn(docker.socket_path)
                self.conn.request(
                    "GET", f"/containers/{name}/archive?path={urllib.parse.quote(path)}"
                )
                r = self.conn.getresponse()
                if r.status == 404:
                    r.read()
                    self.conn.close()
                    raise FileNotFoundError(path)
                if r.status != 200:
                    msg = r.read().decode(errors="replace")
                    self.conn.close()
                    raise DockerError(r.status, msg)
                return r

            def __exit__(self, *exc):
                self.conn.close()

        return _Stream()

    def exec_run(self, name, cmd, timeout=30):
        """Run a command in a running container: (exit code, combined output)."""
        ex = self.call(
            "POST",
            f"/containers/{name}/exec",
            {"Cmd": list(cmd), "AttachStdout": True, "AttachStderr": True},
        )
        conn = _UnixConn(self.socket_path)
        conn.timeout = timeout
        try:
            conn.request(
                "POST",
                f"/exec/{ex['Id']}/start",
                body=json.dumps({"Detach": False, "Tty": False}),
                headers={"Content-Type": "application/json"},
            )
            r = conn.getresponse()
            raw = r.read()
        finally:
            conn.close()
        out, i = [], 0
        while i + 8 <= len(raw):  # multiplexed stream: 8-byte header per frame
            n = int.from_bytes(raw[i + 4 : i + 8], "big")
            out.append(raw[i + 8 : i + 8 + n])
            i += 8 + n
        code = (self.call("GET", f"/exec/{ex['Id']}/json") or {}).get("ExitCode")
        return code, b"".join(out).decode(errors="replace")


def mem_bytes(s):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmgt]?)b?", s.strip().lower())
    if not m:
        raise ValueError(f"bad memory size {s!r}")
    return int(float(m.group(1)) * 1024 ** "_kmgt".index(m.group(2) or "_"))


# ------------------------------------------------------------------------------ servers


class Servers:
    """One Deephaven container per user."""

    def __init__(self, cfg, users, docker):
        self.cfg, self.users, self.docker = cfg, users, docker
        self._locks, self._locks_lock = {}, threading.Lock()
        self.state = self._load_state()

    # state: last login and token expiry per user (survives portal restarts)
    def _load_state(self):
        try:
            with open(self.cfg.state_file) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(self.cfg.state_file), exist_ok=True)
            tmp = self.cfg.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.cfg.state_file)
        except OSError as e:
            print(f"cannot save state: {e}", flush=True)

    def lock(self, user):
        with self._locks_lock:
            return self._locks.setdefault(user, threading.Lock())

    @staticmethod
    def name(user):
        return f"dh-{user}"

    def status(self, user):
        """dict(state=absent|stopped|starting|ready|error, url=..., ...)"""
        c = self.docker.inspect(self.name(user))
        if c is None:
            return {"state": "absent"}
        st = c["State"]
        if not st.get("Running"):
            return {"state": "stopped", "exit": st.get("ExitCode"), "error": st.get("Error")}
        ports = (c["NetworkSettings"].get("Ports") or {}).get("10000/tcp") or []
        host_port = ports[0]["HostPort"] if ports else None
        psk = c["Config"]["Labels"].get(f"{LABEL}.psk")
        ready = self._probe(c)
        return {
            "state": "ready" if ready else "starting",
            "port": host_port,
            "psk": psk,
            "started": st.get("StartedAt"),
            "token_exp": self.state.get(user, {}).get("token_exp"),
        }

    def _probe(self, c):
        nets = c["NetworkSettings"].get("Networks") or {}
        ip = (nets.get(self.cfg.network) or {}).get("IPAddress")
        if not ip:
            return False
        try:
            conn = http.client.HTTPConnection(ip, 10000, timeout=1.5)
            conn.request("GET", "/ide/")
            ok = conn.getresponse().status < 500
            conn.close()
            return ok
        except OSError:
            return False

    def ensure(self, user):
        """Create/start the user's server and give it a fresh token. Idempotent."""
        u = self.users.get(user)
        if u is None:
            raise PermissionError("unknown user")
        with self.lock(user):
            name = self.name(user)
            c = self.docker.inspect(name)
            image_id = self._image_id()
            stale = c is not None and (
                (image_id is not None and c["Image"] != image_id)
                or c["Config"]["Labels"].get(f"{LABEL}.route") != self._route_key(user)
            )
            if stale:
                # image rebuilt or routing changed: replace the container (notebooks live in the volume)
                self.docker.call("DELETE", f"/containers/{name}?force=true")
                c = None
            if c is None:
                self._create(u)
            self.push_token(u)
            c = self.docker.inspect(name)
            if not c["State"].get("Running"):
                self.docker.call("POST", f"/containers/{name}/start")
            self.state.setdefault(user, {})["last_login"] = time.time()
            self._save_state()

    def _host_limits(self):
        try:
            info = self.docker.call("GET", "/info")
            return info.get("NCPU") or 0, info.get("MemTotal") or 0
        except DockerError:
            return 0, 0

    def _create(self, u):
        psk = secrets.token_urlsafe(24)
        # never ask Docker for more than the host has (it refuses CPUs beyond the host's count)
        ncpu, memtotal = self._host_limits()
        cpus = min(u.cpus, ncpu) if ncpu else u.cpus
        mem = min(mem_bytes(u.mem), memtotal) if memtotal else mem_bytes(u.mem)
        heap_mb = max(512, int(mem * 0.75) // (1 << 20))
        start_opts = " ".join(
            filter(
                None,
                [
                    f"-Xmx{heap_mb}m",
                    "-DAuthHandlers=io.deephaven.authentication.psk.PskAuthenticationHandler",
                    f"-Dauthentication.psk={psk}",
                    "-DPeriodicUpdateGraph.targetCycleDurationMillis=250",
                    self.cfg.dh_opts,
                ],
            )
        )
        binds = [f"dhdata-{u.name}:/data/storage"]
        if self.cfg.shared_notebooks:
            binds.append(f"{self.cfg.shared_notebooks}:/data/storage/notebooks/shared:ro")
        body = {
            "Image": self.cfg.image,
            "Hostname": self.name(u.name),
            "Env": [
                f"START_OPTS={start_opts}",
                "QDB_TOKEN_FILE=/run/qdb/token",
                f"QDB_USER={u.name}",
                f"QDB_HOST={self.cfg.questdb_host}",
                "PYTHONPATH=/data/storage/notebooks:/data/storage/notebooks/shared:/data/storage/notebooks/shared/lib",
            ],
            "Labels": {
                f"{LABEL}.user": u.name,
                f"{LABEL}.psk": psk,
                f"{LABEL}.route": self._route_key(u.name),
                **self._route_labels(u.name),
            },
            "ExposedPorts": {"10000/tcp": {}},
            "HostConfig": {
                "PortBindings": {}
                if self.cfg.routing == "subdomain"
                else {"10000/tcp": [{"HostIp": self.cfg.bind_ip, "HostPort": ""}]},
                "Binds": binds,
                "Memory": mem,
                "NanoCpus": int(cpus * 1e9),
                "RestartPolicy": {"Name": "unless-stopped"},
                "LogConfig": {"Type": "json-file", "Config": {"max-size": "50m", "max-file": "3"}},
                "NetworkMode": self.cfg.network,
                "Init": True,
                **CONTAINER_CAPS,
            },
        }
        try:
            self.docker.call("POST", f"/containers/create?name={self.name(u.name)}", body)
        except DockerError as e:
            if e.status == 404 and "image" in str(e).lower():
                raise DockerError(
                    404, f"image {self.cfg.image} not found: build it (docker/portal/setup.sh)"
                ) from e
            raise
        print(f"created server for {u.name} ({mem >> 20} MiB, {cpus:g} cpu)", flush=True)

    def _image_id(self):
        try:
            return self.docker.call("GET", f"/images/{self.cfg.image}/json")["Id"]
        except DockerError:
            return None  # missing image: _create reports it

    def _route_key(self, user):
        if self.cfg.routing != "subdomain":
            return "port"
        return f"subdomain:{self.host_of(user)}:{self.cfg.server_middlewares}"

    def _route_labels(self, user):
        if self.cfg.routing != "subdomain":
            return {}
        r = f"dh-{host_label(user)}"
        labels = {
            "traefik.enable": "true",
            "traefik.docker.network": self.cfg.network,
            f"traefik.http.routers.{r}.rule": f"Host(`{self.host_of(user)}`)",
            f"traefik.http.routers.{r}.entrypoints": self.cfg.traefik_entrypoint,
            f"traefik.http.services.{r}.loadbalancer.server.port": "10000",
        }
        if self.cfg.traefik_certresolver:
            labels[f"traefik.http.routers.{r}.tls.certresolver"] = self.cfg.traefik_certresolver
        if self.cfg.server_middlewares:
            labels[f"traefik.http.routers.{r}.middlewares"] = self.cfg.server_middlewares
        return labels

    def host_of(self, user):
        return f"{host_label(user)}.{self.cfg.domain}"

    def url(self, user, st, request_host=None):
        """Browser URL of a running server, PSK included (the link logs straight in)."""
        q = f"/ide/?psk={urllib.parse.quote(st['psk'])}"
        if self.cfg.routing == "subdomain":
            port = f":{self.cfg.proxy_port}" if self.cfg.proxy_port else ""
            return f"{self.cfg.scheme}://{self.host_of(user)}{port}{q}"
        host = self.cfg.public_host or (request_host or "localhost").split(":")[0]
        return f"http://{host}:{st['port']}{q}"

    def public_url(self, user):
        """The server's address for people (no key in it)."""
        if self.cfg.routing == "subdomain":
            port = f":{self.cfg.proxy_port}" if self.cfg.proxy_port else ""
            return f"{self.cfg.scheme}://{self.host_of(user)}{port}/ide/"
        return f"{self.cfg.public_url}/open"

    def origin(self, user):
        return (
            self.public_url(user).rsplit("/ide/", 1)[0] if self.cfg.routing == "subdomain" else None
        )

    def push_token(self, u):
        token, exp = mint_jwt(self.cfg.jwt_secret, u.name, u.groups, self.cfg.token_ttl)
        self.docker.put_file(self.name(u.name), "/run/qdb/token", token + "\n")
        self.state.setdefault(u.name, {})["token_exp"] = exp

    def stop(self, user):
        with self.lock(user):
            try:
                self.docker.call("POST", f"/containers/{self.name(user)}/stop?t=10")
            except DockerError as e:
                if e.status not in (304, 404):
                    raise

    def sweep(self):
        """Refresh tokens of active users; stop servers of idle or removed users."""
        now = time.time()
        for c in self.docker.managed():
            user = c["Labels"].get(f"{LABEL}.user")
            if c.get("State") != "running" or not user:
                continue
            u = self.users.get(user)
            st = self.state.setdefault(user, {})
            last = max(
                st.get("last_login") or 0, st.get("last_seen") or 0, st.get("last_tool") or 0
            ) or c.get("Created", now)
            try:
                if u is None:
                    print(
                        f"stopping {user}: no longer a user (or no {self.cfg.group_prefix}* group)",
                        flush=True,
                    )
                    self.stop(user)
                elif now - last > self.cfg.session_hours * 3600:
                    print(f"stopping {user}: idle for {(now - last) / 3600:.1f} h", flush=True)
                    self.stop(user)
                elif st.get("token_exp", 0) - now < self.cfg.token_ttl / 3:
                    with self.lock(user):
                        self.push_token(u)
            except Exception as e:  # keep sweeping the others
                print(f"sweep {user}: {e}", flush=True)
        self._save_state()

    def all_servers(self):
        out = []
        for c in self.docker.managed():
            out.append(
                {
                    "user": c["Labels"].get(f"{LABEL}.user"),
                    "state": c.get("State"),
                    "status": c.get("Status"),
                }
            )
        return sorted(out, key=lambda r: r["user"] or "")


# --------------------------------------------------------------------------------- web


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Deephaven · QuestDB</title>
{refresh}<style>
:root{{--bg:#0f1115;--card:#171a21;--line:#262b36;--fg:#e8eaf0;--mut:#8b93a7;--acc:#4fb3ff;--ok:#3ccf91;--warn:#f5b041;--bad:#ff6b6b}}
@media (prefers-color-scheme: light){{:root{{--bg:#f4f5f8;--card:#fff;--line:#e3e6ee;--fg:#141821;--mut:#5d6578;--acc:#0a6fd6;--ok:#13895b;--warn:#a86a00;--bad:#c62828}}}}
*{{box-sizing:border-box}}body{{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg);
min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px}}
.card{{width:100%;max-width:560px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px}}
h1{{font-size:20px;margin:0 0 4px}}.sub{{color:var(--mut);margin:0 0 22px;font-size:14px}}
label{{display:block;font-size:13px;color:var(--mut);margin:14px 0 6px}}
input{{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:transparent;color:var(--fg);font-size:15px}}
button,.btn{{display:inline-block;border:0;border-radius:8px;padding:10px 16px;font-size:15px;font-weight:600;cursor:pointer;text-decoration:none;
background:var(--acc);color:#fff}}.wide{{width:100%;margin-top:20px;text-align:center}}
.ghost{{background:transparent;color:var(--fg);border:1px solid var(--line);font-weight:500}}
.row{{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}}.row form{{margin:0}}
.status{{display:flex;align-items:center;gap:10px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;margin:6px 0 4px}}
.dot{{width:10px;height:10px;border-radius:50%;background:var(--mut)}}.ready .dot{{background:var(--ok)}}.starting .dot{{background:var(--warn)}}
.err{{color:var(--bad);font-size:14px;margin-top:12px}}.meta{{color:var(--mut);font-size:13px;margin-top:14px}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}}td{{padding:6px 4px;border-top:1px solid var(--line)}}
code{{font-size:12px}}
</style></head><body><main class="card">{body}</main></body></html>"""


def page(body, refresh=None):
    r = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return PAGE.format(body=body, refresh=r).encode()


def login_page(error="", next_url=""):
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    nxt = f'<input type="hidden" name="next" value="{html.escape(next_url)}">' if next_url else ""
    return page(f"""<h1>Deephaven on QuestDB</h1><p class="sub">Sign in to open your own Deephaven server.</p>
<form method="post" action="/login">{nxt}<label for="u">User</label><input id="u" name="user" autocomplete="username" autofocus required>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button class="wide" type="submit">Sign in</button></form>{err}""")


class Handler(BaseHTTPRequestHandler):
    server_version = "qdb-portal"
    app = None  # set by main

    # -- helpers
    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=(), frame_origin=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if frame_origin:
            self.send_header("Content-Security-Policy", f"frame-ancestors 'self' {frame_origin}")
        else:
            self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, to, headers=()):
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()

    def _form(self):
        n = int(self.headers.get("Content-Length") or 0)
        return {
            k: v[0]
            for k, v in urllib.parse.parse_qs(self.rfile.read(min(n, 65536)).decode()).items()
        }

    def _session_user(self):
        c = SimpleCookie(self.headers.get("Cookie") or "")
        m = c.get("qdb_portal")
        user = self.app.read_session(m.value) if m else None
        return user if user and self.app.users.get(user) else None

    def _proxy_ok(self):
        got = (self.headers.get("X-Qdb-Proxy-Secret") or "").encode()
        return hmac.compare_digest(got, self.app.cfg.proxy_secret.encode())

    def _user(self):
        """(user, error) for this request; error is None, "forbidden" or a message for the user."""
        if self.app.cfg.auth == "local":
            return self._session_user(), None
        if not self._proxy_ok():
            return None, "forbidden"  # not through Traefik's auth chain: headers cannot be trusted
        name = (
            (
                self.headers.get("X-Auth-Request-Preferred-Username")
                or self.headers.get("X-Auth-Request-User")
                or ""
            )
            .strip()
            .lower()
        )
        if not NAME_RE.match(name) or name in RESERVED or name.startswith("app-"):
            return (
                None,
                f"The user name {name!r} cannot be used here (lower case letters, digits, _ . -).",
            )
        groups = self.app.users.map_groups(
            (self.headers.get("X-Auth-Request-Groups") or "").split(",")
        )
        changed, old = self.app.users.observe(name, groups)
        if changed:
            self.app.groups_changed(name, old)
        if groups and self.app.apps is not None:
            self.app.apps.unblock(name)
        if not groups:
            return None, (
                f"You are signed in as {name}, but not in any {self.app.cfg.group_prefix}* group, "
                "so you have no data access. Ask an administrator to add you to one."
            )
        return name, None

    def _deny(self, err):
        if err == "forbidden":
            return self._send(403, b"forbidden", "text/plain")
        out = f'<a class="btn ghost" href="{html.escape(self.app.cfg.logout_url)}">Sign out</a>'
        return self._send(
            403,
            page(
                f'<h1>No access</h1><p class="err">{html.escape(err)}</p><div class="row">{out}</div>'
            ),
        )

    def _authz(self):
        """Traefik forward-auth for <user>.<domain>: the owner and admins only."""
        user, err = self._user()
        if err:
            return self._send(403, b"forbidden", "text/plain")
        host = (self.headers.get("X-Forwarded-Host") or "").split(":")[0].lower()
        u = self.app.users.get(user)
        apps = self.app.apps
        app_name = apps.name_from_host(host) if apps is not None else None
        if app_name is not None:  # app-<name>.<domain>: its viewers
            if apps.can_view(user, app_name):
                return self._send(200, b"", "text/plain")
            return self._send(403, b"not shared with you", "text/plain")
        if host == self.app.servers.host_of(user) or (u is not None and u.is_admin):
            return self._send(200, b"", "text/plain")
        return self._send(403, b"not your server", "text/plain")

    def log_message(self, fmt, *args):
        sys.stdout.write("%s %s\n" % (self.address_string(), fmt % args))

    # -- routes
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if path == "/internal/apps/connect":
            return self._app_connect()
        if self.app.cfg.auth == "proxy":
            if path == "/authz":
                return self._authz()
            user, err = self._user()
            if err:
                return self._deny(err)
            if path in ("/", "/login"):
                return self._home(user)
        else:
            user = self._session_user()
        if preview.get(self, path, user, login_page):
            return
        if publishing.get(self, path, user, login_page):
            return
        if self._extra_get(path, user):
            return
        if path in ("/", "/login"):
            return self._home(user) if user else self._send(200, login_page())
        if path == "/api/me" and user:
            st = self.app.servers.status(user)
            st.pop("psk", None)
            return self._send(
                200, json.dumps({"user": user, "server": st}).encode(), "application/json"
            )
        if path == "/open" and user:
            st = self.app.servers.status(user)
            if st["state"] != "ready":
                return self._redirect("/")
            return self._redirect(self.app.servers.url(user, st, self.headers.get("Host")))
        return self._redirect("/") if not user else self._send(404, page("<h1>Not found</h1>"))

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/internal/offboard":
            return self._offboard()
        if self.app.cfg.auth == "proxy":
            user, err = self._user()
            if err:
                return self._deny(err)
            if self._extra_post(path, user):
                return
            return self._actions(path, user)
        if path == "/login":
            f = self._form()
            user = (f.get("user") or "").strip().lower()
            nxt = f.get("next") or ""
            if not self.app.authenticate(user, f.get("password") or "", self.client_address[0]):
                return self._send(401, login_page("Wrong user name or password.", nxt))
            try:
                self.app.servers.ensure(user)
            except Exception as e:
                return self._send(500, login_page(f"Could not start your server: {e}"))
            if self.app.apps is not None:
                self.app.apps.unblock(user)
            to = (
                nxt
                if nxt.startswith("/oauth/authorize?")
                or nxt in ("/chat", "/connect", "/apps", "/preview/")
                else "/"
            )
            return self._redirect(to, [("Set-Cookie", self.app.session_cookie(user))])
        user = self._session_user()
        if not user:
            if path == "/oauth/authorize":
                return self._send(401, login_page("Sign in first."))
            return self._redirect("/")
        if path == "/logout":
            return self._redirect(
                "/", [("Set-Cookie", "qdb_portal=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict")]
            )
        if self._extra_post(path, user):
            return
        return self._actions(path, user)

    def _actions(self, path, user):
        try:
            flags = self.app.servers.state.setdefault(user, {})
            if path in ("/server/start", "/server/restart"):
                flags.pop("stopped_by_user", None)
            if path == "/server/start":
                self.app.servers.ensure(user)
            elif path == "/server/restart":
                self.app.servers.stop(user)
                self.app.servers.ensure(user)
            elif path == "/server/stop":
                flags["stopped_by_user"] = True
                self.app.servers.stop(user)
            elif path == "/admin/stop" and self.app.users.get(user).is_admin:
                target = self._form().get("user", "")
                if NAME_RE.match(target):
                    self.app.servers.stop(target)
        except Exception as e:
            return self._send(
                500,
                page(
                    f'<h1>Error</h1><p class="err">{html.escape(str(e))}</p><a class="btn ghost" href="/">Back</a>'
                ),
            )
        return self._redirect("/")

    # -- Claude: chat, "connect Claude" page, OAuth consent ---------------------------------------
    def _json(self, code, obj, headers=()):
        return self._send(code, json.dumps(obj, default=str).encode(), "application/json", headers)

    def _body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1 << 20:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def _query(self):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))

    def _extra_get(self, path, user):
        """Routes added for Claude. True when handled."""
        if path == "/oauth/authorize":
            self._authorize_page(user, self._query())
            return True
        if not user:
            return False
        chat = self.app.chat
        q = self._query()
        if path == "/chat":
            st = self.app.servers.status(user)
            cfg = {
                "user": user,
                "enabled": chat.enabled,
                "models": self.app.cfg.claude_models,
                "serverOrigin": self.app.servers.origin(user),
                "psk": st.get("psk"),
                "suggestions": chat_ui.SUGGESTIONS,
            }
            self._send(200, chat_ui.chat_page(cfg))
        elif path == "/api/server":
            st = self.app.servers.status(user)
            self._json(200, {"state": st["state"]})
        elif path == "/api/chat/list":
            b = chat.budget(user)
            self._json(
                200,
                {
                    "conversations": chat.list(user),
                    "used": b.used(),
                    "budget_left": b.left(),
                    "enabled": chat.enabled,
                },
            )
        elif path == "/api/chat/conv":
            try:
                c = chat.load(user, q.get("id", ""))
            except ValueError:
                c = None
            if c is None:
                self._json(404, {"error": "no such chat"})
            else:
                self._json(
                    200,
                    {
                        "id": c["id"],
                        "title": c.get("title"),
                        "model": c.get("model"),
                        "display": c.get("display", []),
                        "running": chat.running(user, c["id"]),
                    },
                )
        elif path == "/api/chat/events":
            self._sse(user, q.get("conv", ""), int(q.get("since") or 0))
        elif path == "/connect":
            self._connect_page(user)
        elif self.app.apps is not None and (path == "/apps" or path.startswith("/apps/")):
            self._apps_get(path, user)
        else:
            return False
        return True

    def _extra_post(self, path, user):
        if publishing.post(self, path, user):
            return True
        if preview.post(self, path, user):
            return True
        if path == "/oauth/authorize":
            self._authorize_decision(user)
            return True
        if path.startswith("/api/chat/"):
            if (
                self.headers.get("X-Qdb-Chat") != "1"
            ):  # plain forms cannot set it: no cross-site requests
                self._json(403, {"error": "forbidden"})
                return True
            try:
                body = self._body_json()
                chat = self.app.chat
                if path == "/api/chat/send":
                    cid = chat.send(user, body.get("conv"), body.get("text"), body.get("model"))
                    self._json(200, {"conv": cid, "since": 0})
                elif path == "/api/chat/stop":
                    chat.stop(user, body.get("conv", ""))
                    self._json(200, {})
                elif path == "/api/chat/delete":
                    chat.delete(user, body.get("conv", ""))
                    self._json(200, {})
                else:
                    self._json(404, {"error": "not found"})
            except ValueError as e:
                self._json(400, {"error": str(e)})
            return True
        if self.app.apps is not None and path.startswith("/apps/"):
            self._apps_post(path, user)
            return True
        if path == "/connect/token":
            f = self._form()
            days = max(1, min(int(f.get("days") or 30), 365))
            token = self.app.oauth.personal_token(user, f.get("label") or "token", days)
            self._connect_page(user, new_token=token)
            return True
        if path == "/connect/revoke":
            self.app.oauth.revoke(user, self._form().get("id", ""))
            self._redirect("/connect")
            return True
        return False

    def _sse(self, user, cid, since):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            while True:
                evs, done = self.app.chat.events(user, cid, since)
                for e in evs:
                    self.wfile.write(f"data: {json.dumps(e, default=str)}\n\n".encode())
                    since = e["seq"] + 1
                if done and not evs:
                    self.wfile.write(b"event: end\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                if not evs:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _connect_page(self, user, new_token=None):
        cfg = self.app.cfg
        if not cfg.mcp_enabled:
            return self._send(
                404,
                page("<h1>Not available</h1><p>The MCP endpoint is turned off (PORTAL_MCP).</p>"),
            )
        url = cfg.mcp_url + "/mcp"
        rows = "".join(
            f"<tr><td>{html.escape(g['client_name'])}<br><span class='meta'>{'token' if g['kind'] == 'pat' else 'app'} · "
            f"since {time.strftime('%Y-%m-%d', time.gmtime(g['created']))}"
            + (
                f" · used {time.strftime('%Y-%m-%d %H:%M', time.gmtime(g['last_used']))} UTC"
                if g.get("last_used")
                else ""
            )
            + (
                f" · expires {time.strftime('%Y-%m-%d', time.gmtime(g['expires']))}"
                if g.get("expires")
                else ""
            )
            + f"</span></td><td style='text-align:right'><form method='post' action='/connect/revoke'>"
            f"<input type='hidden' name='id' value='{html.escape(g['id'])}'><button class='ghost' style='padding:4px 10px;font-size:13px'>"
            f"Revoke</button></form></td></tr>"
            for g in self.app.oauth.grants_of(user)
        )
        tok = ""
        if new_token:
            tok = (
                f"<div class='status'><span>Your new token (shown once):<br><code style='word-break:break-all'>"
                f"{html.escape(new_token)}</code></span></div>"
            )
        body = f"""<h1>Connect Claude</h1><p class="sub">Use Claude Desktop, claude.ai or Claude Code with your Deephaven
server: the same tools as the portal chat, acting as you.</p>
<label>MCP server URL</label><input readonly value="{html.escape(url)}" onclick="this.select()">
<p class="meta"><b>Claude (claude.ai, Desktop, mobile):</b> add a custom connector with this URL, then sign in
when asked. The hosted Claude apps connect from Anthropic's cloud, so this URL must be reachable from the
internet over HTTPS.<br><b>Claude Code:</b> <code>claude mcp add --transport http deephaven {html.escape(url)}</code>,
then <code>/mcp</code> to sign in (works on your own network).<br><b>Other MCP clients</b> that take a fixed
header: create a token below and send <code>Authorization: Bearer &lt;token&gt;</code>.</p>{tok}
<form method="post" action="/connect/token" class="row"><input name="label" placeholder="token name (e.g. laptop)"
style="flex:1;min-width:160px"><input name="days" type="number" min="1" max="365" value="30" style="width:90px">
<button class="ghost">Create token</button></form>
<p class="meta"><b>Connected apps and tokens</b></p><table>{rows or "<tr><td class='meta'>none yet</td></tr>"}</table>
<p class="meta">Access follows your QuestDB groups as of your last sign-in to this portal; after
{cfg.mcp_stale_days:g} days without one, connected apps must wait until you sign in again.</p>
<div class="row"><a class="btn ghost" href="/">Back</a><a class="btn ghost" href="/chat">Chat in the portal</a></div>"""
        return self._send(200, page(body))

    def _authorize_page(self, user, q, error=None):
        oauth = self.app.oauth
        try:
            client, p = oauth.check_authorize(q)
        except Exception as e:  # bad client or redirect URI: never redirect, show it
            return self._send(
                400, page(f'<h1>Cannot connect</h1><p class="err">{html.escape(str(e))}</p>')
            )
        if p.get("error"):
            return self._redirect(oauth.error_redirect(p, *p["error"]))
        if not user:
            nxt = "/oauth/authorize?" + urllib.parse.urlencode(q)
            return self._send(200, login_page("Sign in to connect an app.", nxt))
        host = urllib.parse.urlsplit(p["redirect_uri"]).hostname or "?"
        local = oauth_mod.LOOPBACK.match(p["redirect_uri"]) is not None
        warn = (
            (
                "<p class='err'>This app runs on your own computer (it receives the sign-in at a local address). "
                "Only continue if you started it yourself, just now.</p>"
            )
            if local
            else ""
        )
        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{html.escape(v)}">'
            for k, v in q.items()
            if k
            in (
                "client_id",
                "redirect_uri",
                "state",
                "code_challenge",
                "code_challenge_method",
                "response_type",
                "scope",
                "resource",
            )
        )
        consent = oauth.consent_token(user, p)
        body = f"""<h1>Connect {html.escape(client["client_name"])}?</h1>
<p class="sub">It asks to work with your Deephaven server as <b>{html.escape(user)}</b>.</p>
<div class="status"><span>It will be able to read and change your notebooks, run code in your server, start and
stop it, and query QuestDB with your access ({html.escape(", ".join(self.app.users.get(user).groups))}).</span></div>
<p class="meta">Access is sent to <b>{html.escape(host)}</b>{" (" + html.escape(client["client_id"]) + ")" if client.get("cimd") else ""}.
You can revoke it at any time on the <a href="/connect">Connect Claude</a> page.</p>{warn}
<form method="post" action="/oauth/authorize" class="row">{hidden}<input type="hidden" name="consent" value="{consent}">
<button name="decision" value="allow">Allow</button><button class="ghost" name="decision" value="deny">Deny</button></form>"""
        return self._send(200, page(body))

    def _authorize_decision(self, user):
        oauth = self.app.oauth
        f = self._form()
        try:
            client, p = oauth.check_authorize(f)
        except Exception as e:
            return self._send(
                400, page(f'<h1>Cannot connect</h1><p class="err">{html.escape(str(e))}</p>')
            )
        if p.get("error"):
            return self._redirect(oauth.error_redirect(p, *p["error"]))
        if not user or not oauth.check_consent(user, p, f.get("consent")):
            return self._send(
                400,
                page(
                    '<h1>Expired</h1><p class="err">This page expired; start again from the app.</p>'
                ),
            )
        if f.get("decision") != "allow":
            return self._redirect(
                oauth.error_redirect(p, "access_denied", "the user denied access")
            )
        return self._redirect(oauth.issue_code(user, client, p))

    # -- published apps ------------------------------------------------------------------------------
    def _apps_catalog(self, user, msg="", publish_name=""):
        apps = self.app.apps
        sums = [apps.summary(user, n) for n in apps.visible(user)]
        u = self.app.users.get(user)
        can = u is not None and (
            not self.app.cfg.apps_groups
            or u.is_admin
            or bool(set(u.groups) & set(self.app.cfg.apps_groups))
        )
        return self._send(
            200,
            apps_ui.catalog_page(
                user, sums, can, msg, chat=self.app.chat.enabled, publish_name=publish_name
            ),
        )

    def _apps_get(self, path, user):
        apps = self.app.apps
        if path == "/apps":
            return self._apps_catalog(
                user, self._query().get("msg", ""), self._query().get("publish", "")
            )
        parts = path.split("/")[2:]
        name = parts[0]
        if not apps.can_view(user, name):
            return self._send(
                404,
                page(
                    "<h1>Not found</h1><p>No such app, or it is not shared with you.</p>"
                    '<a class="btn ghost" href="/apps">All apps</a>'
                ),
            )
        if parts[1:] == ["logs"]:
            if not apps.can_manage(user, name):
                return self._send(403, b"owner or admin only", "text/plain")
            return self._send(
                200,
                apps.logs(name, self._query().get("lines", 300)).encode(),
                "text/plain; charset=utf-8",
            )
        if parts[1:]:
            return self._send(404, page("<h1>Not found</h1>"))
        a, st = apps.get(name), apps.status(name)
        origin = apps.origin(name)
        if origin is None and st.get("psk"):  # port routing: the app's published port
            c = self.app.docker.inspect(apps.container(name)) or {}
            ports = ((c.get("NetworkSettings") or {}).get("Ports") or {}).get("10000/tcp") or []
            host = (
                self.app.cfg.public_host or (self.headers.get("Host") or "localhost").split(":")[0]
            )
            origin = f"http://{host}:{ports[0]['HostPort']}" if ports else ""
        messages = {
            "starting": "Starting the app server (about 30 s)...",
            "stopped": "This app is stopped.",
            "absent": "This app is not deployed.",
            "error": "The app's notebook failed.",
        }
        msg = messages.get(st["state"], "")
        if st.get("reason"):
            msg += f" ({st['reason']})"
        cfg = {
            "name": name,
            "title": a.get("title") or name,
            "owner": a["owner"],
            "version": st.get("version"),
            "state": st["state"],
            "stateLabel": apps_ui._state_label(st),
            "fields": st.get("fields", []),
            "origin": origin,
            "psk": st.get("psk") if st["state"] == "running" else None,
            "message": msg,
            "error": st.get("error") if apps.can_manage(user, name) else None,
        }
        return self._send(
            200,
            apps_ui.viewer_page(cfg),
            frame_origin=self.app.servers.origin(user) if a.get("preview") else None,
        )

    def _apps_post(self, path, user):
        apps = self.app.apps
        f = self._form()
        parts = path.split("/")[2:]
        try:
            if parts == ["publish"]:
                apps.publish(
                    user,
                    (f.get("name") or "").strip(),
                    f.get("notebook") or "",
                    title=f.get("title") or None,
                    viewers=f.get("viewers") or None,
                )
                return self._redirect(
                    f"/apps?msg={urllib.parse.quote('Published; it starts in about 30 s.')}"
                )
            if len(parts) != 2:
                return self._send(404, page("<h1>Not found</h1>"))
            name, action = parts
            apps._need_manage(user, name)
            if action in ("start", "restart"):
                apps.deploy(name)
            elif action == "stop":
                apps.stop(name, "stopped by its owner")
            elif action == "rollback":
                a = apps.get(name)
                n = int(f.get("version") or 0)
                apps._version(a, n)
                with apps.lock:
                    a["current"] = n
                    apps._save()
                apps.deploy(name)
            elif action == "settings":
                apps.settings(name, viewers=f.get("viewers", ""))
            elif action == "delete":
                apps.delete(name)
            else:
                return self._send(404, page("<h1>Not found</h1>"))
            return self._redirect("/apps")
        except tools.ToolError as e:
            return self._apps_catalog(user, str(e))
        except (ValueError, DockerError) as e:
            return self._apps_catalog(user, f"Failed: {e}")

    def _app_connect(self):
        """GET /internal/apps/connect?app=x from a user's server (qdb_apps.published): bearer = the
        QuestDB token the portal gave that server. Returns how to reach the app if its owner shared it."""
        apps = self.app.apps
        auth = self.headers.get("Authorization") or ""
        claims = (
            verify_jwt(self.app.cfg.jwt_secret, auth[7:].strip())
            if auth[:7].lower() == "bearer "
            else None
        )
        if claims is None:
            return self._json(401, {"error": "a valid server token is required"})
        if apps is None:
            return self._json(404, {"error": "published apps are turned off"})
        name = self._query().get("app", "")
        user = claims.get("sub", "")
        if not apps.can_view(user, name):
            return self._json(404, {"error": f"no app {name!r} shared with {user}"})
        st = apps.status(name)
        if st["state"] not in ("running", "starting"):
            return self._json(409, {"error": f"{name} is {st['state']}", "state": st["state"]})
        return self._json(
            200,
            {
                "app": name,
                "host": apps.container(name),
                "port": 10000,
                "psk": st.get("psk"),
                "app_id": f"qdb.app.{name}",
                "state": st["state"],
                "fields": [x["name"] for x in st.get("fields", [])],
            },
        )

    def _offboard(self):
        """POST /internal/offboard?user=x from inside the portal container (sso-user.sh disable):
        revoke Claude access, forget the user's groups, stop their server."""
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return self._send(403, b"forbidden", "text/plain")
        user = self._query().get("user", "")
        if not NAME_RE.match(user):
            return self._send(400, b"bad user", "text/plain")
        n, napps, failures = self.app.offboard(user)
        msg = f"{user}: {n} Claude grant(s) revoked, {napps} app(s) stopped, server stopped\n"
        if failures:
            msg += (
                "app key rotation failed (those apps may still accept old keys): "
                + "; ".join(failures)
                + "\n"
            )
        return self._send(200, msg.encode(), "text/plain")

    def _home(self, user):
        u = self.app.users.get(user)
        st = self.app.servers.status(user)
        stopped_by_user = self.app.servers.state.get(user, {}).get("stopped_by_user")
        if self.app.cfg.auth == "proxy" and (
            st["state"] == "absent" or (st["state"] == "stopped" and not stopped_by_user)
        ):
            try:  # first sign-in, or stopped by the system (idle, offboarding): start it right away
                self.app.servers.ensure(user)
            except Exception as e:
                return self._send(
                    500,
                    page(
                        f'<h1>Error</h1><p class="err">Could not start your server: {html.escape(str(e))}</p>'
                    ),
                )
            st = self.app.servers.status(user)
        state = st["state"]
        label = {
            "ready": "Running",
            "starting": "Starting… (about 20 s)",
            "stopped": "Stopped",
            "absent": "Not created yet",
        }[state]
        if state == "ready":
            link = self.app.servers.url(user, st, self.headers.get("Host"))
            shown = link.split("?")[0]
            main = (
                '<a class="btn wide" href="/open" target="_blank" rel="noopener">Open Deephaven</a>'
                f'<p class="meta">Your server: <code>{html.escape(shown)}</code><br>'
                + (
                    f'<a href="#" onclick="navigator.clipboard.writeText({html.escape(json.dumps(link))});this.textContent=\'Link copied\';return false">'
                    "Copy sign-in link</a> · anyone with this link works in your server, with your data access.</p>"
                    if self.app.cfg.auth == "local"
                    else "Only you (and administrators) can open it, after signing in.</p>"
                )
            )
        elif state == "starting":
            main = ""
        else:
            main = '<form method="post" action="/server/start"><button class="wide">Start my server</button></form>'
        ctl = []
        if state in ("ready", "starting"):
            ctl.append(
                '<form method="post" action="/server/restart"><button class="ghost">Restart</button></form>'
            )
            ctl.append(
                '<form method="post" action="/server/stop"><button class="ghost">Stop</button></form>'
            )
        if self.app.cfg.auth == "proxy":
            ctl.append(
                f'<a class="btn ghost" href="{html.escape(self.app.cfg.logout_url)}">Sign out</a>'
            )
        else:
            ctl.append(
                '<form method="post" action="/logout"><button class="ghost">Sign out</button></form>'
            )
        groups = ", ".join(u.groups) or "none"
        exp = st.get("token_exp")
        meta = f"QuestDB groups: <b>{html.escape(groups)}</b> · {html.escape(u.mem)} RAM · {u.cpus:g} CPU"
        if exp:
            meta += f"<br>Data access token renews automatically (current one valid until {time.strftime('%H:%M UTC', time.gmtime(exp))})."
        admin = ""
        if u.is_admin:
            rows = "".join(
                f"<tr><td>{html.escape(s['user'] or '?')}</td><td>{html.escape(s['status'] or '')}</td><td>"
                + (
                    f'<form method="post" action="/admin/stop"><input type="hidden" name="user" value="{html.escape(s["user"])}">'
                    f'<button class="ghost" style="padding:4px 10px;font-size:13px">Stop</button></form>'
                    if s["state"] == "running"
                    else ""
                )
                + "</td></tr>"
                for s in self.app.servers.all_servers()
            )
            admin = f'<p class="meta"><b>All servers</b></p><table>{rows}</table>'
        claude = ""
        if self.app.apps is not None and not (self.app.chat.enabled or self.app.cfg.mcp_enabled):
            claude = '<div class="row"><a class="btn ghost" href="/apps">Published apps</a></div>'
        if self.app.chat.enabled or self.app.cfg.mcp_enabled:
            links = []
            if self.app.chat.enabled:
                links.append('<a class="btn" href="/chat">Chat with Claude</a>')
            if self.app.cfg.mcp_enabled:
                links.append(
                    '<a class="btn ghost" href="/connect">Connect Claude Desktop / Code</a>'
                )
            if self.app.apps is not None:
                links.append('<a class="btn ghost" href="/apps">Published apps</a>')
            claude = (
                '<p class="meta"><b>Claude</b>: describe what you want; Claude writes the notebooks, runs them in '
                'your server and shows the live tables.</p><div class="row">'
                + "".join(links)
                + "</div>"
            )
        body = f"""<h1>Hi {html.escape(user)}</h1><p class="sub">Your personal Deephaven server, fed live from QuestDB.</p>
<div class="status {state}"><span class="dot"></span><span>{label}</span></div>{main}
<div class="row">{"".join(ctl)}</div>{claude}<p class="meta">{meta}</p>{admin}"""
        return self._send(200, page(body, refresh=2 if state == "starting" else None))


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.docker = Docker(cfg.docker_socket)
        self.servers = Servers(cfg, None, self.docker)
        self.users = (
            ProxyUsers(cfg, self.servers.state)
            if cfg.auth == "proxy"
            else Users(cfg.users_file, cfg)
        )
        self.servers.users = self.users
        self._fails = {}
        # Claude: one tool registry (tools.py) behind the portal chat and the MCP endpoint
        self.executor = dhexec.DeephavenExecutor(self.servers, self.docker)
        self.notebooks = tools.NotebookStore(self.docker, self.servers)
        self.questdb = tools.QuestDb(cfg, mint_jwt)
        self.chat = chat_mod.ChatService(self, cfg)
        self.oauth = oauth_mod.OAuthServer(
            cfg.secret,
            cfg.oauth_file,
            issuer=cfg.mcp_url,
            resource=cfg.mcp_url + "/mcp",
            authorize_url=cfg.public_url + "/oauth/authorize",
        )
        self.apps = apps_mod.Apps(self, cfg, sys.modules[__name__]) if cfg.apps_enabled else None
        self.mcp = mcpserver.McpServer(self, lambda user: chat_mod.guide(self, user))

    def offboard(self, user):
        """The user left: revoke every Claude grant, forget their groups, stop their server.
        Returns (grants revoked, apps stopped, app rotation failures); the server always stops."""
        n = self.oauth.revoke_user(user)
        st = self.servers.state.get(user)
        old = list(st.get("groups") or []) if st is not None else []
        if not old:
            u = self.users.get(user)
            old = list(u.groups) if u is not None else []
        if st is not None and self.cfg.auth == "proxy":
            st["groups"] = []
        try:
            self.executor.reset(user)
        except Exception:
            pass
        napps, failures = 0, []
        try:
            if self.apps is not None:
                napps, failures = self.apps.offboard(user, old)
        except Exception as e:
            failures.append(str(e))
        finally:
            self.servers.stop(user)
        return n, napps, failures

    def mcp_user_ok(self, user):
        """MCP calls act with the groups seen at the user's last portal sign-in; refuse when that is old
        (an offboarded or regrouped user is only noticed when they come through single sign-on)."""
        if self.users.get(user) is None:
            return False
        if self.cfg.auth != "proxy":
            return True
        seen = (self.servers.state.get(user) or {}).get("last_seen") or 0
        return time.time() - seen < self.cfg.mcp_stale_days * 86400

    def groups_changed(self, user, old_groups=None):
        """The IdP changed a user's groups: apps they lost access to get new keys (in the background; a
        first sign-in, old_groups None, revokes nothing) and a running server gets a token with the new ones."""
        if self.apps is not None:
            self.apps.groups_changed(user, old_groups)
        try:
            u = self.users.get(user)
            c = self.docker.inspect(self.servers.name(user))
            if u is not None and c is not None and c["State"].get("Running"):
                with self.servers.lock(user):
                    self.servers.push_token(u)
                print(f"{user}: groups now {u.groups}, token re-issued", flush=True)
        except Exception as e:  # never fail the sign-in; the sweep refreshes tokens anyway
            print(f"{user}: token re-issue failed: {e}", flush=True)

    def authenticate(self, user, password, ip):
        key = (user, ip)
        n, until = self._fails.get(key, (0, 0))
        if time.time() < until:
            time.sleep(1)
            return False
        u = self.users.get(user)
        ok = u is not None and check_password(password, u.pw_hash)
        if not ok:
            n += 1
            self._fails[key] = (n, time.time() + 300 if n >= 5 else 0)
            time.sleep(0.5)
        else:
            self._fails.pop(key, None)
        return ok

    def session_cookie(self, user):
        exp = int(time.time() + self.cfg.session_hours * 3600)
        msg = f"{user}|{exp}"
        sig = b64url(hmac.new(self.cfg.secret, msg.encode(), hashlib.sha256).digest())
        val = b64url(f"{msg}|{sig}".encode())
        secure = "; Secure" if self.cfg.secure_cookies else ""
        return f"qdb_portal={val}; Max-Age={int(self.cfg.session_hours * 3600)}; Path=/; HttpOnly; SameSite=Strict{secure}"

    def read_session(self, val):
        try:
            user, exp, sig = b64url_dec(val).decode().rsplit("|", 2)
            want = b64url(
                hmac.new(self.cfg.secret, f"{user}|{exp}".encode(), hashlib.sha256).digest()
            )
            if hmac.compare_digest(sig, want) and time.time() < int(exp):
                return user
        except (ValueError, UnicodeDecodeError):
            pass
        return None

    def reaper(self):
        while True:
            try:
                self.servers.sweep()
                if self.apps is not None:
                    self.apps.sweep()
            except Exception as e:
                print(f"sweep failed: {e}", flush=True)
            time.sleep(min(60, max(5, self.cfg.token_ttl // 10)))


class McpHandler(BaseHTTPRequestHandler):
    """The public MCP + OAuth endpoints (PORTAL_MCP_PORT, routed as mcp.<domain> without single sign-on:
    Claude's servers call it with bearer tokens). Users sign in only at /oauth/authorize on the portal."""

    app = None
    protocol_version = "HTTP/1.1"
    server_version = "qdb-mcp"
    sys_version = ""

    def log_message(self, fmt, *args):
        if os.environ.get("PORTAL_VERBOSE"):
            super().log_message(fmt, *args)

    def _cors(self):
        return [
            ("Access-Control-Allow-Origin", "*"),
            (
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, Mcp-Protocol-Version, Mcp-Session-Id",
            ),
            ("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS"),
            ("Access-Control-Expose-Headers", "WWW-Authenticate, Mcp-Session-Id"),
        ]

    def _send(self, code, obj=None, headers=(), ctype="application/json"):
        body = b"" if obj is None else (obj if isinstance(obj, bytes) else json.dumps(obj).encode())
        self.send_response(code)
        for k, v in list(headers) + self._cors():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-store")
        if body or code not in (202, 204):
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4 << 20:
            raise ValueError("request too large")
        return self.rfile.read(n)

    def _path(self):
        return urllib.parse.urlparse(self.path).path.rstrip("/") or "/"

    def do_OPTIONS(self):
        self._send(204)

    def do_GET(self):
        path, oauth = self._path(), self.app.oauth
        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            return self._send(200, oauth.resource_metadata())
        if path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
            return self._send(200, oauth.server_metadata())
        if path == "/healthz":
            return self._send(200, {"ok": True})
        if path == "/mcp":  # no server-initiated stream
            return self._send(405, {"error": "use POST"}, [("Allow", "POST")])
        if path == "/":
            return self._send(
                200,
                f"Deephaven MCP server. Connect with {self.app.cfg.mcp_url}/mcp\n".encode(),
                ctype="text/plain",
            )
        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        return self._send(405, {"error": "no sessions"}, [("Allow", "POST")])

    def do_POST(self):
        path, oauth = self._path(), self.app.oauth
        try:
            body = self._read()
        except ValueError as e:
            return self._send(413, {"error": str(e)})
        try:
            if path == "/oauth/register":
                return self._send(201, oauth.register(json.loads(body or b"{}")))
            if path == "/oauth/token":
                form = dict(urllib.parse.parse_qsl(body.decode()))
                return self._send(200, oauth.token(form))
            if path == "/oauth/revoke":
                oauth.revoke_token(dict(urllib.parse.parse_qsl(body.decode())).get("token"))
                return self._send(200, {})
        except oauth_mod.OAuthError as e:
            return self._send(e.status, e.body())
        except ValueError:
            return self._send(
                400, {"error": "invalid_request", "error_description": "malformed body"}
            )
        if path != "/mcp":
            return self._send(404, {"error": "not found"})
        auth = self.headers.get("Authorization") or ""
        user = oauth.verify(auth[7:].strip()) if auth[:7].lower() == "bearer " else None
        if user is None:
            return self._send(
                401,
                {"error": "invalid_token"},
                [("WWW-Authenticate", oauth.challenge("invalid_token" if auth else None))],
            )
        if not self.app.mcp_user_ok(user):
            return self._send(
                401,
                {
                    "error": "invalid_token",
                    "error_description": "sign in to the portal again to refresh your access",
                },
                [("WWW-Authenticate", oauth.challenge("invalid_token"))],
            )
        status, payload = self.app.mcp.handle(user, body)
        return self._send(status, payload)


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
