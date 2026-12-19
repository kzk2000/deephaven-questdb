"""The portal application object: wires users, servers, Claude services and published apps together,
and holds the session cookie, sign-in throttling, offboarding and the reaper."""

import hashlib
import hmac
import time

import apps as apps_mod
import apps_tools  # noqa: F401  (registers the app_* tools)
import chat as chat_mod
import dhexec
import mcpserver
import notebooks
import oauth as oauth_mod
import tools_notebooks  # noqa: F401  (registers the notebook_* tools)
import tools_questdb
import tools_run  # noqa: F401  (registers the server and code tools)
from auth import ProxyUsers, Users, b64url, b64url_dec, check_password, mint_jwt
from dockerapi import Docker
from servers import Servers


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
        self.notebooks = notebooks.NotebookStore(self.docker, self.servers)
        self.questdb = tools_questdb.QuestDb(cfg, mint_jwt)
        self.chat = chat_mod.ChatService(self, cfg)
        self.oauth = oauth_mod.OAuthServer(
            cfg.secret,
            cfg.oauth_file,
            issuer=cfg.mcp_url,
            resource=cfg.mcp_url + "/mcp",
            authorize_url=cfg.public_url + "/oauth/authorize",
        )
        self.apps = apps_mod.Apps(self, cfg) if cfg.apps_enabled else None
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
        if self.cfg.auth == "proxy":
            # tombstone: the leaver's old session (oauth2-proxy accepts it for minutes) must not
            # restore anything; `reenable` clears it (sso-user.sh add / POST /internal/reenable)
            st = self.servers.state.setdefault(user, {})
            st["groups"] = []
            st["offboarded_at"] = time.time()
            self.servers._save_state()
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

    def reenable(self, user):
        """An administrator lets an offboarded user back in. True when there was a tombstone."""
        had = self.cfg.auth == "proxy" and self.users.reenable(user)
        if had:
            self.servers._save_state()
        return had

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
