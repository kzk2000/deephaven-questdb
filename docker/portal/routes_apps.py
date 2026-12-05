"""Portal routes for published apps: the catalog, viewer pages, actions, and how a user's
server finds an app (`/internal/apps/connect`)."""

import urllib.parse

import apps_ui
import tools
from auth import may_publish, verify_jwt
from dockerapi import DockerError
from pages import not_found_page


class AppsRoutes:
    """Mixed into `handler.Handler`; uses its `_send`, `_json`, `_query`, `_form`, `_redirect`, `app`."""

    def _apps_catalog(self, user, msg="", publish_name=""):
        apps = self.app.apps
        sums = [apps.summary(user, n) for n in apps.visible(user)]
        u = self.app.users.get(user)
        can = u is not None and may_publish(self.app.cfg, u)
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
                not_found_page(
                    "<p>No such app, or it is not shared with you.</p>",
                    '<a class="btn ghost" href="/apps">All apps</a>',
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
            return self._send(404, not_found_page())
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
                return self._send(404, not_found_page())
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
                return self._send(404, not_found_page())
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
