"""Portal routes for Claude: chat, the Connect Claude page and the OAuth consent step."""

import json
import urllib.parse

import chat_ui
import oauth as oauth_mod
from pages import authorize_page, cannot_connect_page, connect_page, login_page, page


class ClaudeRoutes:
    """Mixed into `handler.Handler`; uses its `reply`, `reply_json`, `_query`, `_form`, `app`."""

    # GET path -> handler(user); handled here, others fall through (the handler returns False)
    _CLAUDE_GET = {
        "/chat": "_chat_page",
        "/api/server": "_api_server",
        "/api/chat/list": "_api_chat_list",
        "/api/chat/conv": "_api_chat_conv",
        "/api/chat/events": "_api_chat_events",
        "/connect": "_connect_page",
    }

    def _claude_get(self, path, user):
        """Chat and Connect Claude routes. True when handled."""
        name = self._CLAUDE_GET.get(path)
        if name is None:
            return False
        getattr(self, name)(user)
        return True

    def _chat_page(self, user):
        st = self.app.servers.status(user)
        cfg = {
            "user": user,
            "enabled": self.app.chat.enabled,
            "models": self.app.cfg.claude_models,
            "serverOrigin": self.app.servers.origin(user),
            "psk": st.get("psk"),
            "suggestions": chat_ui.SUGGESTIONS,
        }
        self.reply(200, chat_ui.chat_page(cfg))

    def _api_server(self, user):
        self.reply_json(200, {"state": self.app.servers.status(user)["state"]})

    def _api_chat_list(self, user):
        chat = self.app.chat
        b = chat.budget(user)
        self.reply_json(
            200,
            {
                "conversations": chat.list(user),
                "used": b.used(),
                "budget_left": b.left(),
                "enabled": chat.enabled,
            },
        )

    def _api_chat_conv(self, user):
        chat = self.app.chat
        try:
            c = chat.load(user, self._query().get("id", ""))
        except ValueError:
            c = None
        if c is None:
            return self.reply_json(404, {"error": "no such chat"})
        self.reply_json(
            200,
            {
                "id": c["id"],
                "title": c.get("title"),
                "model": c.get("model"),
                "display": c.get("display", []),
                "running": chat.running(user, c["id"]),
            },
        )

    def _api_chat_events(self, user):
        q = self._query()
        self._sse(user, q.get("conv", ""), int(q.get("since") or 0))

    def _claude_post(self, path, user):
        """Chat API and Connect Claude token routes. True when handled."""
        if path.startswith("/api/chat/"):
            if (
                self.headers.get("X-Qdb-Chat") != "1"
            ):  # plain forms cannot set it: no cross-site requests
                self.reply_json(403, {"error": "forbidden"})
                return True
            try:
                body = self.read_json()
                chat = self.app.chat
                if path == "/api/chat/send":
                    cid = chat.send(user, body.get("conv"), body.get("text"), body.get("model"))
                    self.reply_json(200, {"conv": cid, "since": 0})
                elif path == "/api/chat/stop":
                    chat.stop(user, body.get("conv", ""))
                    self.reply_json(200, {})
                elif path == "/api/chat/delete":
                    chat.delete(user, body.get("conv", ""))
                    self.reply_json(200, {})
                else:
                    self.reply_json(404, {"error": "not found"})
            except ValueError as e:
                self.reply_json(400, {"error": str(e)})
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
            return self.reply(
                404,
                page("<h1>Not available</h1><p>The MCP endpoint is turned off (PORTAL_MCP).</p>"),
            )
        return self.reply(
            200,
            connect_page(
                cfg.mcp_url, self.app.oauth.grants_of(user), cfg.mcp_stale_days, new_token
            ),
        )

    def _authorize_page(self, user, q, error=None):
        oauth = self.app.oauth
        try:
            client, p = oauth.check_authorize(q)
        except Exception as e:  # bad client or redirect URI: never redirect, show it
            return self.reply(400, cannot_connect_page(str(e)))
        if p.get("error"):
            return self._redirect(oauth.error_redirect(p, *p["error"]))
        if not user:
            nxt = "/oauth/authorize?" + urllib.parse.urlencode(q)
            return self.reply(200, login_page("Sign in to connect an app.", nxt))
        host = urllib.parse.urlsplit(p["redirect_uri"]).hostname or "?"
        local = oauth_mod.LOOPBACK.match(p["redirect_uri"]) is not None
        groups = self.app.users.get(user).groups
        return self.reply(
            200, authorize_page(client, user, groups, host, local, q, oauth.consent_token(user, p))
        )

    def _authorize_decision(self, user):
        oauth = self.app.oauth
        f = self._form()
        try:
            client, p = oauth.check_authorize(f)
        except Exception as e:
            return self.reply(400, cannot_connect_page(str(e)))
        if p.get("error"):
            return self._redirect(oauth.error_redirect(p, *p["error"]))
        if not user or not oauth.check_consent(user, p, f.get("consent")):
            return self.reply(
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
