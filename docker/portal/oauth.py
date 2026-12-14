"""OAuth 2.1 authorization server for the MCP endpoint, so Claude (claude.ai, Desktop, Code) and other
MCP clients connect as the signed-in user.

    MCP client ──▶ https://mcp.<domain>/mcp                         401 + resource_metadata pointer
               ──▶ https://mcp.<domain>/.well-known/oauth-protected-resource        (RFC 9728)
               ──▶ https://mcp.<domain>/.well-known/oauth-authorization-server     (RFC 8414)
               ──▶ https://mcp.<domain>/oauth/register    dynamic client registration (RFC 7591)
       browser ──▶ https://<domain>/oauth/authorize       behind single sign-on: consent page
               ──▶ https://mcp.<domain>/oauth/token       code + PKCE S256 -> access + refresh token

* The user signs in with the portal's own single sign-on (the authorize page sits behind the same
  forward-auth chain as the portal), then approves the client on a consent page that shows where
  the client will receive the code.
* Clients: dynamic registration, or a Client ID Metadata Document (the client_id is an HTTPS URL
  the server fetches). Public clients only (PKCE S256 required). Redirect URIs: HTTPS, or loopback
  HTTP matched without the port (RFC 8252, Claude Code).
* Access tokens: HMAC-signed, 1 hour, bound to the resource and to a grant. Refresh tokens:
  random, stored hashed, rotated on every use (a reused one revokes the grant: theft detection).
  Users see and revoke their grants in the portal; revoking takes effect on the next request.
* Personal access tokens: the same signed tokens with a long lifetime, for MCP clients that take
  a fixed Authorization header.
"""

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 600
SCOPE = "dh"
MAX_CLIENTS = 2000
UNUSED_CLIENT_TTL = 3600  # a registration that never got a grant is dropped after this
REGISTER_PER_IP = 10  # registrations per source address per REGISTER_WINDOW
REGISTER_WINDOW = 3600
LOOPBACK = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/.*)?$")


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _h(s):
    return hashlib.sha256(s.encode()).hexdigest()


class OAuthError(Exception):
    def __init__(self, error, description="", status=400):
        super().__init__(description or error)
        self.error, self.description, self.status = error, description, status

    def body(self):
        d = {"error": self.error}
        if self.description:
            d["error_description"] = self.description
        return d


def redirect_matches(registered, given):
    if given in registered:
        return True
    g = urllib.parse.urlsplit(given)
    if not LOOPBACK.match(given):
        return False
    for r in registered:  # loopback: any port (RFC 8252 7.3; Claude Code uses localhost too)
        u = urllib.parse.urlsplit(r)
        if (
            LOOPBACK.match(r)
            and u.hostname == g.hostname
            and u.path == g.path
            and u.query == g.query
        ):
            return True
    return False


def valid_redirect(uri):
    u = urllib.parse.urlsplit(uri)
    if u.fragment:
        return False
    return (u.scheme == "https" and bool(u.hostname)) or bool(LOOPBACK.match(uri))


FETCH_MAX_BYTES = 65536
FETCH_TIMEOUT = 5  # seconds, connect and each read
FETCH_DEADLINE = 10  # seconds for the whole fetch


def public_address(ip):
    """True for a globally routable address (not private, loopback, link-local, multicast,
    reserved, unspecified, cloud metadata 169.254.0.0/16 or CGNAT 100.64.0.0/10)."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not a.is_multicast


class _PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to an address that was checked, with the certificate verified against the host name
    (no second DNS lookup, so a rebinding resolver cannot swap the address after the check)."""

    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def fetch_metadata(url, resolve=socket.getaddrinfo, connect=_PinnedHTTPS):
    """GET a client-metadata JSON document: https only, no redirects, every resolved address must
    be public (the connection goes to one of those, not to a fresh lookup), 64 KiB, 5 s per
    operation and 10 s overall."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        raise ValueError("https URL required")
    port = u.port or 443
    infos = resolve(u.hostname, port, type=socket.SOCK_STREAM)
    ips = [i[4][0] for i in infos]
    if not ips or not all(public_address(ip) for ip in ips):
        raise ValueError("host resolves to a non-public address")
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    conn = connect(u.hostname, ips[0], port, FETCH_TIMEOUT)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "Host": u.netloc})
        r = conn.getresponse()
        if r.status != 200:  # includes every redirect: not followed
            raise ValueError(f"HTTP {r.status}")
        deadline = time.monotonic() + FETCH_DEADLINE
        body = b""
        while len(body) <= FETCH_MAX_BYTES:
            chunk = r.read(8192)
            if not chunk:
                break
            body += chunk
            if time.monotonic() > deadline:
                raise ValueError("fetch too slow")
        if len(body) > FETCH_MAX_BYTES:
            raise ValueError("document too large")
        return json.loads(body)
    finally:
        conn.close()


class OAuthServer:
    def __init__(self, secret, state_path, issuer, resource, authorize_url, fetch=None):
        self.key = hmac.new(secret, b"qdb-mcp-access-token", hashlib.sha256).digest()
        self.state_path = state_path
        self.issuer, self.resource, self.authorize_url = issuer.rstrip("/"), resource, authorize_url
        self.lock = threading.RLock()
        self.codes = {}
        self.cimd_cache = {}
        self.fetch = fetch or self._fetch
        self.db = self._load()

    # ---------------------------------------------------------------- persistence
    def _load(self):
        try:
            with open(self.state_path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d.setdefault("clients", {})
        d.setdefault("grants", {})
        return d

    def _save(self):
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.db, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state_path)

    # ---------------------------------------------------------------- metadata
    def resource_metadata(self):
        return {
            "resource": self.resource,
            "authorization_servers": [self.issuer],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
            "resource_name": "Deephaven on QuestDB",
        }

    def server_metadata(self):
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.authorize_url,
            "token_endpoint": self.issuer + "/oauth/token",
            "registration_endpoint": self.issuer + "/oauth/register",
            "revocation_endpoint": self.issuer + "/oauth/revoke",
            "scopes_supported": [SCOPE, "offline_access"],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "client_id_metadata_document_supported": True,
        }

    def challenge(self, error=None):
        h = f'Bearer resource_metadata="{self.issuer}/.well-known/oauth-protected-resource", scope="{SCOPE}"'
        if error:
            h += f', error="{error}"'
        return h

    # ---------------------------------------------------------------- clients
    def register(self, meta, source=None):
        if not isinstance(meta, dict):
            raise OAuthError("invalid_client_metadata", "JSON object expected")
        uris = meta.get("redirect_uris")
        if (
            not isinstance(uris, list)
            or not uris
            or len(uris) > 10
            or not all(isinstance(u, str) and valid_redirect(u) for u in uris)
        ):
            raise OAuthError("invalid_redirect_uri", "redirect_uris: HTTPS or loopback http URLs")
        name = str(meta.get("client_name") or "MCP client")[:80]
        with self.lock:
            self._rate_limit(source)
            self._prune_clients()
            if len(self.db["clients"]) >= MAX_CLIENTS:
                raise OAuthError("temporarily_unavailable", "too many registered clients", 503)
            cid = "mcp-" + secrets.token_urlsafe(16)
            c = {
                "client_id": cid,
                "client_name": name,
                "redirect_uris": uris,
                "client_uri": meta.get("client_uri")
                if isinstance(meta.get("client_uri"), str)
                else None,
                "created": int(time.time()),
            }
            self.db["clients"][cid] = c
            self._save()
        return {
            **c,
            "client_id_issued_at": c["created"],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }

    def _rate_limit(self, source):
        """At most REGISTER_PER_IP registrations per source per window (the unauthenticated endpoint
        otherwise fills MAX_CLIENTS for everyone). A source of None (unit tests) is not limited."""
        if source is None:
            return
        now = time.time()
        hits = getattr(self, "_reg_hits", None)
        if hits is None:
            hits = self._reg_hits = {}
        for k in [k for k, v in hits.items() if not v or v[-1] < now - REGISTER_WINDOW]:
            del hits[k]
        recent = [t for t in hits.get(source, []) if t > now - REGISTER_WINDOW]
        if len(recent) >= REGISTER_PER_IP:
            raise OAuthError(
                "temporarily_unavailable", "too many registrations from this address", 429
            )
        hits[source] = [*recent, now]

    def _prune_clients(self):
        used = {g["client_id"] for g in self.db["grants"].values()}
        cutoff = time.time() - UNUSED_CLIENT_TTL
        for cid in [
            k for k, c in self.db["clients"].items() if k not in used and c["created"] < cutoff
        ]:
            del self.db["clients"][cid]

    def client(self, client_id):
        if client_id.startswith("https://"):
            return self._cimd(client_id)
        c = self.db["clients"].get(client_id)
        if c is None:
            raise OAuthError("invalid_client", "unknown client_id", 401)
        return c

    def _fetch(self, url):
        return fetch_metadata(url)

    def _cimd(self, url):
        u = urllib.parse.urlsplit(url)
        if u.scheme != "https" or not u.hostname or u.path in ("", "/") or u.fragment:
            raise OAuthError(
                "invalid_client", "client_id metadata URL must be HTTPS with a path", 401
            )
        hit = self.cimd_cache.get(url)
        if hit and hit[0] > time.time():
            return hit[1]
        try:
            doc = self.fetch(url)
        except Exception as e:
            raise OAuthError("invalid_client", f"cannot fetch client metadata: {e}", 401) from None
        uris = doc.get("redirect_uris") if isinstance(doc, dict) else None
        if (
            not isinstance(doc, dict)
            or doc.get("client_id") != url
            or not isinstance(uris, list)
            or not all(isinstance(x, str) and valid_redirect(x) for x in uris)
        ):
            raise OAuthError("invalid_client", "client metadata document invalid", 401)
        c = {
            "client_id": url,
            "client_name": str(doc.get("client_name") or u.hostname)[:80],
            "redirect_uris": uris,
            "client_uri": doc.get("client_uri"),
            "cimd": True,
        }
        self.cimd_cache[url] = (time.time() + 3600, c)
        return c

    # ---------------------------------------------------------------- authorization
    def check_authorize(self, q):
        """Validate an /oauth/authorize request: (client, params). Errors that must not redirect
        (bad client or redirect URI) raise OAuthError; others are returned to the client."""
        cid = q.get("client_id") or ""
        client = self.client(cid)
        redirect = q.get("redirect_uri") or (
            client["redirect_uris"][0] if len(client["redirect_uris"]) == 1 else ""
        )
        if not redirect or not redirect_matches(client["redirect_uris"], redirect):
            raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
        p = {
            "client_id": cid,
            "redirect_uri": redirect,
            "state": q.get("state") or "",
            "code_challenge": q.get("code_challenge") or "",
            "scope": q.get("scope") or SCOPE,
            "resource": q.get("resource") or self.resource,
        }
        if q.get("response_type") != "code":
            p["error"] = ("unsupported_response_type", "response_type must be code")
        elif q.get("code_challenge_method") != "S256" or not re.fullmatch(
            r"[A-Za-z0-9_-]{43,128}", p["code_challenge"]
        ):
            p["error"] = ("invalid_request", "PKCE with code_challenge_method=S256 is required")
        elif p["resource"].rstrip("/") != self.resource.rstrip("/"):
            p["error"] = ("invalid_target", "unknown resource")
        return client, p

    def consent_token(self, user, p):
        msg = json.dumps(
            [
                user,
                p["client_id"],
                p["redirect_uri"],
                p["code_challenge"],
                p["state"],
                int(time.time()) // 600,
            ],
            separators=(",", ":"),
        )
        return _b64(hmac.new(self.key, msg.encode(), hashlib.sha256).digest())

    def check_consent(self, user, p, token):
        for skew in (0, 1):
            msg = json.dumps(
                [
                    user,
                    p["client_id"],
                    p["redirect_uri"],
                    p["code_challenge"],
                    p["state"],
                    int(time.time()) // 600 - skew,
                ],
                separators=(",", ":"),
            )
            if hmac.compare_digest(
                token or "", _b64(hmac.new(self.key, msg.encode(), hashlib.sha256).digest())
            ):
                return True
        return False

    def issue_code(self, user, client, p):
        code = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            for k in [k for k, v in self.codes.items() if v["exp"] < now]:
                del self.codes[k]
            self.codes[_h(code)] = {
                "user": user,
                "client_id": client["client_id"],
                "client_name": client["client_name"],
                "redirect_uri": p["redirect_uri"],
                "challenge": p["code_challenge"],
                "exp": now + CODE_TTL,
            }
        q = {"code": code, "iss": self.issuer}
        if p["state"]:
            q["state"] = p["state"]
        return _append(p["redirect_uri"], q)

    def error_redirect(self, p, error, desc):
        q = {"error": error, "error_description": desc, "iss": self.issuer}
        if p.get("state"):
            q["state"] = p["state"]
        return _append(p["redirect_uri"], q)

    # ---------------------------------------------------------------- tokens
    def token(self, form):
        gt = form.get("grant_type")
        if gt == "authorization_code":
            return self._code_grant(form)
        if gt == "refresh_token":
            return self._refresh_grant(form)
        raise OAuthError("unsupported_grant_type")

    def _code_grant(self, f):
        with self.lock:
            c = self.codes.pop(_h(f.get("code") or ""), None)
        if c is None or c["exp"] < time.time():
            raise OAuthError("invalid_grant", "code invalid or expired")
        if f.get("client_id") and f["client_id"] != c["client_id"]:
            raise OAuthError("invalid_grant", "code was issued to another client")
        if (f.get("redirect_uri") or c["redirect_uri"]) != c["redirect_uri"]:
            raise OAuthError("invalid_grant", "redirect_uri mismatch")
        verifier = f.get("code_verifier") or ""
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) or not hmac.compare_digest(
            _b64(hashlib.sha256(verifier.encode()).digest()), c["challenge"]
        ):
            raise OAuthError("invalid_grant", "PKCE verification failed")
        gid = secrets.token_urlsafe(12)
        with self.lock:
            self.db["grants"][gid] = {
                "user": c["user"],
                "client_id": c["client_id"],
                "client_name": c["client_name"],
                "kind": "oauth",
                "created": int(time.time()),
                "last_used": int(time.time()),
            }
            out = self._tokens(gid)
            self._save()
        return out

    def _refresh_grant(self, f):
        rt = f.get("refresh_token") or ""
        h = _h(rt)
        with self.lock:
            for gid, g in self.db["grants"].items():
                if g.get("refresh") == h:
                    if g.get("refresh_exp", 0) < time.time():
                        raise OAuthError("invalid_grant", "refresh token expired")
                    if f.get("client_id") and f["client_id"] != g["client_id"]:
                        raise OAuthError("invalid_grant", "refresh token of another client")
                    out = self._tokens(gid)
                    self._save()
                    return out
                if h in g.get("old_refresh", []):  # reuse of a rotated token: revoke the grant
                    del self.db["grants"][gid]
                    self._save()
                    raise OAuthError("invalid_grant", "refresh token reused; grant revoked")
        raise OAuthError("invalid_grant", "refresh token invalid")

    def _tokens(self, gid):
        g = self.db["grants"][gid]
        refresh = secrets.token_urlsafe(32)
        if g.get("refresh"):
            g["old_refresh"] = (g.get("old_refresh", []) + [g["refresh"]])[-5:]
        g["refresh"] = _h(refresh)
        g["refresh_exp"] = int(time.time()) + REFRESH_TTL
        return {
            "access_token": self.sign(g["user"], gid, ACCESS_TTL),
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL,
            "refresh_token": refresh,
            "scope": SCOPE,
        }

    def sign(self, user, gid, ttl):
        payload = _b64(
            json.dumps(
                {"sub": user, "gid": gid, "aud": self.resource, "exp": int(time.time()) + int(ttl)},
                separators=(",", ":"),
            ).encode()
        )
        sig = _b64(hmac.new(self.key, payload.encode(), hashlib.sha256).digest())
        return f"qdbm.{payload}.{sig}"

    def verify(self, token):
        """The user a bearer token stands for, or None."""
        try:
            prefix, payload, sig = (token or "").split(".")
        except ValueError:
            return None
        if prefix != "qdbm" or not hmac.compare_digest(
            sig, _b64(hmac.new(self.key, payload.encode(), hashlib.sha256).digest())
        ):
            return None
        try:
            c = json.loads(_unb64(payload))
        except ValueError:
            return None
        if c.get("exp", 0) < time.time() or c.get("aud") != self.resource:
            return None
        with self.lock:
            g = self.db["grants"].get(c.get("gid"))
            if g is None or g["user"] != c.get("sub"):
                return None
            if time.time() - g.get("last_used", 0) > 300:
                g["last_used"] = int(time.time())
                self._save()
        return c["sub"]

    def revoke_token(self, token):
        h = _h(token or "")
        with self.lock:
            for gid, g in list(self.db["grants"].items()):
                if g.get("refresh") == h:
                    del self.db["grants"][gid]
                    self._save()
                    return

    # ---------------------------------------------------------------- user-facing grants
    def personal_token(self, user, label, days):
        gid = secrets.token_urlsafe(12)
        with self.lock:
            self.db["grants"][gid] = {
                "user": user,
                "client_id": "pat",
                "client_name": label[:60] or "token",
                "kind": "pat",
                "created": int(time.time()),
                "last_used": 0,
                "expires": int(time.time() + days * 86400),
            }
            self._save()
        return self.sign(user, gid, days * 86400)

    def grants_of(self, user):
        now = time.time()
        with self.lock:
            for gid in [
                k
                for k, g in self.db["grants"].items()
                if g.get("expires", now + 1) < now
                or (g["kind"] == "oauth" and g.get("refresh_exp", now + 1) < now)
            ]:
                del self.db["grants"][gid]
            return [
                {
                    "id": k,
                    **{x: g[x] for x in ("client_name", "kind", "created", "last_used") if x in g},
                    "expires": g.get("expires"),
                }
                for k, g in self.db["grants"].items()
                if g["user"] == user
            ]

    def revoke(self, user, gid):
        with self.lock:
            g = self.db["grants"].get(gid)
            if g and g["user"] == user:
                del self.db["grants"][gid]
                self._save()
                return True
        return False

    def revoke_user(self, user):
        with self.lock:
            n = 0
            for gid in [k for k, g in self.db["grants"].items() if g["user"] == user]:
                del self.db["grants"][gid]
                n += 1
            if n:
                self._save()
            return n


def _append(url, params):
    u = urllib.parse.urlsplit(url)
    q = (u.query + "&" if u.query else "") + urllib.parse.urlencode(params)
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, q, u.fragment))
