"""The portal's HTTP handler: sign-in, the home page, server actions, forward-auth.

The Claude routes (chat, Connect Claude, OAuth consent) are in `routes_claude`, the published-app
routes in `routes_apps`; both are mixed into `Handler`.
"""

import hmac
import json
import re
import sys
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler

import preview
import publishing
from auth import NAME_RE, RESERVED
from httputil import BodyError, content_length
from pages import error_page, home_page, login_page, no_access_page, not_found_page
from routes_apps import AppsRoutes
from routes_claude import ClaudeRoutes


class Handler(ClaudeRoutes, AppsRoutes, BaseHTTPRequestHandler):
    server_version = "qdb-portal"
    timeout = 120  # seconds a connection may stall on a read or write
    app = None  # set by main

    # -- helpers
    def reply(self, code, body, ctype="text/html; charset=utf-8", headers=(), frame_origin=None):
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
        n = content_length(self.headers, 65536)
        return {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}

    def reply_json(self, code, obj, headers=()):
        return self.reply(code, json.dumps(obj, default=str).encode(), "application/json", headers)

    def read_json(self):
        n = content_length(self.headers, 1 << 20)
        return json.loads(self.rfile.read(n) or b"{}")

    def _query(self):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))

    # -- who is calling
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
        if self.app.users.offboarded(name):
            return None, (
                f"{name} was offboarded. Ask an administrator to let you back in "
                "(sso-user.sh add, which also clears the offboarding)."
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
            return self.reply(403, b"forbidden", "text/plain")
        return self.reply(403, no_access_page(err, self.app.cfg.logout_url))

    def _authz(self):
        """Traefik forward-auth for <user>.<domain>: the owner and admins only."""
        user, err = self._user()
        if err:
            return self.reply(403, b"forbidden", "text/plain")
        host = (self.headers.get("X-Forwarded-Host") or "").split(":")[0].lower()
        u = self.app.users.get(user)
        apps = self.app.apps
        app_name = apps.name_from_host(host) if apps is not None else None
        if app_name is not None:  # app-<name>.<domain>: its viewers
            if apps.can_view(user, app_name):
                return self.reply(200, b"", "text/plain")
            return self.reply(403, b"not shared with you", "text/plain")
        if host == self.app.servers.host_of(user) or (u is not None and u.is_admin):
            return self.reply(200, b"", "text/plain")
        return self.reply(403, b"not your server", "text/plain")

    def log_message(self, fmt, *args):
        line = re.sub(
            r"psk=[^&\s\"]*", "psk=...", fmt % args
        )  # the server key never reaches the log
        sys.stdout.write("%s %s\n" % (self.address_string(), line))

    # -- routes
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/healthz":
            return self.reply(200, b"ok", "text/plain")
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
            return self._home(user) if user else self.reply(200, login_page())
        if path == "/api/me" and user:
            st = self.app.servers.status(user)
            st.pop("psk", None)
            return self.reply(
                200, json.dumps({"user": user, "server": st}).encode(), "application/json"
            )
        if path == "/open" and user:
            st = self.app.servers.status(user)
            if st["state"] != "ready":
                return self._redirect("/")
            return self._redirect(self.app.servers.url(user, st, self.headers.get("Host")))
        return self._redirect("/") if not user else self.reply(404, not_found_page())

    def _same_origin(self):
        """CSRF guard for state-changing requests: the browser says the request comes from the portal's
        own origin. The SSO cookie covers every subdomain, so a published app's page (another origin of
        the same site) could otherwise make its viewer's browser POST here. Fetch metadata first
        (`Sec-Fetch-Site`), else Origin, else Referer; a request with none of them is refused."""
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if site:
            return site == "same-origin"
        own = self.app.cfg.public_url
        origin = self.headers.get("Origin")
        if origin:
            return origin.rstrip("/") == own
        ref = self.headers.get("Referer") or ""
        return ref == own or ref.startswith(own + "/")

    def do_POST(self):
        try:
            return self._post()
        except BodyError as e:
            return self.reply(413, str(e).encode(), "text/plain")

    def _post(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/internal/offboard":  # loopback only, no cookie
            return self._offboard()
        if path == "/internal/reenable":
            return self._reenable()
        if not self._same_origin():
            return self.reply(403, b"cross-site request refused", "text/plain")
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
                return self.reply(401, login_page("Wrong user name or password.", nxt))
            try:
                self.app.servers.ensure(user)
            except Exception as e:
                return self.reply(500, login_page(f"Could not start your server: {e}"))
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
                return self.reply(401, login_page("Sign in first."))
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
            return self.reply(500, error_page(str(e), back=True))
        return self._redirect("/")

    def _extra_get(self, path, user):
        """Routes added for Claude and published apps. True when handled."""
        if path == "/oauth/authorize":
            self._authorize_page(user, self._query())
            return True
        if not user:
            return False
        if self._claude_get(path, user):
            return True
        if self.app.apps is not None and (path == "/apps" or path.startswith("/apps/")):
            self._apps_get(path, user)
            return True
        return False

    def _extra_post(self, path, user):
        if publishing.post(self, path, user):
            return True
        if preview.post(self, path, user):
            return True
        if path == "/oauth/authorize":
            self._authorize_decision(user)
            return True
        if self._claude_post(path, user):
            return True
        if self.app.apps is not None and path.startswith("/apps/"):
            self._apps_post(path, user)
            return True
        return False

    def _offboard(self):
        """POST /internal/offboard?user=x from inside the portal container (sso-user.sh disable):
        revoke Claude access, forget the user's groups, stop their server."""
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return self.reply(403, b"forbidden", "text/plain")
        user = self._query().get("user", "")
        if not NAME_RE.match(user):
            return self.reply(400, b"bad user", "text/plain")
        n, napps, failures = self.app.offboard(user)
        msg = f"{user}: {n} Claude grant(s) revoked, {napps} app(s) stopped, server stopped\n"
        if failures:
            msg += (
                "app key rotation failed (those apps may still accept old keys): "
                + "; ".join(failures)
                + "\n"
            )
        return self.reply(200, msg.encode(), "text/plain")

    def _reenable(self):
        """POST /internal/reenable?user=x from inside the portal container (sso-user.sh add): clear the
        offboarding of a user an administrator lets back in; the next sign-in restores their groups."""
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return self.reply(403, b"forbidden", "text/plain")
        user = self._query().get("user", "")
        if not NAME_RE.match(user):
            return self.reply(400, b"bad user", "text/plain")
        had = self.app.reenable(user)
        msg = "re-enabled" if had else "was not offboarded"
        return self.reply(200, f"{user}: {msg}\n".encode(), "text/plain")

    def _home(self, user):
        app = self.app
        u = app.users.get(user)
        st = app.servers.status(user)
        stopped_by_user = app.servers.state.get(user, {}).get("stopped_by_user")
        if app.cfg.auth == "proxy" and (
            st["state"] == "absent" or (st["state"] == "stopped" and not stopped_by_user)
        ):
            try:  # first sign-in, or stopped by the system (idle, offboarding): start it right away
                app.servers.ensure(user)
            except Exception as e:
                return self.reply(500, error_page(f"Could not start your server: {e}"))
            st = app.servers.status(user)
        link = (
            app.servers.url(user, st, self.headers.get("Host")) if st["state"] == "ready" else None
        )
        return self.reply(
            200,
            home_page(
                user=user,
                u=u,
                st=st,
                link=link,
                auth=app.cfg.auth,
                logout_url=app.cfg.logout_url,
                servers=app.servers.all_servers() if u.is_admin else [],
                chat_enabled=app.chat.enabled,
                mcp_enabled=app.cfg.mcp_enabled,
                apps_enabled=app.apps is not None,
            ),
        )
