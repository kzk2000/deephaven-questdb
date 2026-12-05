"""Authenticated, additive Data Workspace preview. No credentials in overview responses."""

import mimetypes
from pathlib import Path

DIST = Path(__file__).resolve().parent / "frontend" / "dist"


def overview(app, user):
    u = app.users.get(user)
    st = app.servers.status(user)
    entries = []
    if app.apps is not None:
        for name in app.apps.visible(user):
            a = app.apps.get(name)
            status = app.apps.status(name)
            entries.append(
                {
                    "name": name,
                    "title": a.get("title") or name,
                    "description": a.get("description") or "",
                    "owner": a["owner"],
                    "state": status["state"],
                    "version": a.get("current"),
                    "can_manage": app.apps.can_manage(user, name),
                }
            )
    return {
        "user": {"name": user, "is_admin": bool(u and u.is_admin)},
        "workspace": {"state": st["state"]},
        "apps": entries,
        "features": {
            "apps": app.apps is not None,
            "assistant": app.chat.enabled,
            "connections": app.cfg.mcp_enabled,
        },
        "logout_url": app.cfg.logout_url if app.cfg.auth == "proxy" else None,
    }


def get(handler, path, user, login_page):
    if path != "/api/preview/overview" and path != "/preview" and not path.startswith("/preview/"):
        return False
    if not user:
        if path == "/api/preview/overview":
            handler.reply_json(401, {"error": "Sign in to continue."})
        else:
            handler.reply(200, login_page(next_url="/preview/"))
        return True
    if path == "/api/preview/overview":
        try:
            handler.reply_json(200, overview(handler.app, user))
        except Exception:
            handler.reply_json(
                503, {"error": "Workspace status is temporarily unavailable. Please retry."}
            )
        return True
    if path == "/preview":
        handler._redirect("/preview/")
        return True
    relative = path[len("/preview/") :]
    if relative and not relative.startswith("assets/"):
        handler.reply(404, b"Not found", "text/plain")
        return True
    target = (DIST / (relative or "index.html")).resolve()
    if not target.is_relative_to(DIST.resolve()) or not target.is_file():
        handler.reply(
            404, b"Preview asset unavailable. Build docker/portal/frontend first.", "text/plain"
        )
        return True
    mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    handler.reply(200, target.read_bytes(), mime)
    return True


def post(handler, path, user):
    if path != "/api/preview/server/start":
        return False
    if not user or handler.headers.get("X-Qdb-Preview") != "1":
        handler.reply_json(403, {"error": "Request not allowed."})
        return True
    try:
        handler.app.servers.state.setdefault(user, {}).pop("stopped_by_user", None)
        handler.app.servers.ensure(user)
        handler.reply_json(200, {"state": handler.app.servers.status(user)["state"]})
    except Exception:
        handler.reply_json(
            503,
            {"error": "Could not start your workspace. Please retry or contact an administrator."},
        )
    return True
