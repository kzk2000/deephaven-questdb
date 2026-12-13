"""The public MCP + OAuth HTTP endpoints (their own port, no single sign-on in front)."""

import hmac
import json
import os
import urllib.parse
from http.server import BaseHTTPRequestHandler

import oauth as oauth_mod
from httputil import BodyError, content_length


class McpHandler(BaseHTTPRequestHandler):
    """The public MCP + OAuth endpoints (PORTAL_MCP_PORT, routed as mcp.<domain> without single sign-on:
    Claude's servers call it with bearer tokens). Users sign in only at /oauth/authorize on the portal."""

    app = None
    protocol_version = "HTTP/1.1"
    server_version = "qdb-mcp"
    sys_version = ""
    timeout = 30  # seconds a connection may stall (slow-loris); keep-alive connections idle out too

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
        return self.rfile.read(content_length(self.headers, 4 << 20))

    def _source(self):
        """The caller's address: the one Traefik appended to X-Forwarded-For (the last entry; earlier
        ones are client-supplied), trusted only when Traefik vouches for the request with the proxy
        secret (other containers on the network can reach this port directly); else the socket peer."""
        secret = self.app.cfg.proxy_secret
        got = self.headers.get("X-Qdb-Proxy-Secret") or ""
        if secret and hmac.compare_digest(got.encode(), secret.encode()):
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            if xff:
                return xff
        return self.client_address[0]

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
        except BodyError as e:
            return self._send(413, {"error": str(e)})
        try:
            if path == "/oauth/register":
                return self._send(201, oauth.register(json.loads(body or b"{}"), self._source()))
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
