"""Who is who: tokens, passwords, users (local users file or the IdP's proxy headers), names."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

from config import mem_bytes


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64url_dec(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(key, msg):
    """HMAC-SHA256 of the str `msg`, base64url."""
    return b64url(hmac.new(key, msg.encode(), hashlib.sha256).digest())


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
    sig = sign(secret, f"{header}.{payload}")
    return f"{header}.{payload}.{sig}", claims["exp"]


def verify_jwt(secret, token):
    """Claims of a token minted by mint_jwt (signature and expiry checked), else None."""
    try:
        header, payload, sig = token.split(".")
        want = sign(secret, f"{header}.{payload}")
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


class User:
    def __init__(self, name, pw_hash, groups, mem, cpus):
        self.name, self.pw_hash, self.groups, self.mem, self.cpus = name, pw_hash, groups, mem, cpus

    @property
    def is_admin(self):
        return "admin" in self.groups


NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,31}$")
# host names next to the users' <user>.<domain>: nobody may be called that
RESERVED = {"auth", "keycloak", "sso", "portal", "www", "traefik", "mcp", "apps"}


def may_publish(cfg, user):
    """Whether `user` may publish apps: anyone, or only PORTAL_APPS_GROUPS and admins."""
    return not cfg.apps_groups or user.is_admin or bool(set(user.groups) & set(cfg.apps_groups))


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

    def offboarded(self, name):
        """True from an offboarding until an administrator re-enables the user (`reenable`): their
        old session must not bring back groups, apps or tokens."""
        return bool((self.state.get(name) or {}).get("offboarded_at"))

    def reenable(self, name):
        return (self.state.get(name) or {}).pop("offboarded_at", None) is not None

    def get(self, name):
        st = self.state.get(name)
        if not st or not st.get("groups") or st.get("offboarded_at"):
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
