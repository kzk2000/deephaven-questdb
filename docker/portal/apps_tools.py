"""Tools for published apps (app_list, app_publish, ...), registered on import."""

import time

import tools
from tools import ToolError


def _apps(ctx):
    a = getattr(ctx.app, "apps", None)
    if a is None:
        raise ToolError("published apps are turned off on this platform (PORTAL_APPS)")
    ctx.user_obj  # noqa: B018  (data access required)
    return a


def _fmt_summary(s):
    st = s["status"]
    lines = [
        f"{s['name']} ({s['title']}) - {st['state']}"
        + (f", v{st.get('version')}" if st.get("version") else ""),
        f"  owner {s['owner']}; viewers: {', '.join(s['viewers']) or 'owner and admins only'}",
        f"  page: {s['url']}",
    ]
    if s.get("notebook"):
        lines.append(f"  notebook: {s['notebook']} (current version {s['version']})")
    if st.get("fields"):
        lines.append(
            "  shows: "
            + ", ".join(
                f"{f['name']} ({f['kind']}"
                + (f", {f['rows']:,} rows" if f.get("rows") is not None else "")
                + ")"
                for f in st["fields"]
            )
        )
    if s.get("tables"):
        lines.append("  reads QuestDB tables: " + ", ".join(s["tables"]))
    if s.get("needs_tables") or (s.get("tables") == [] and s.get("version")):
        lines.append(
            "  WARNING: no QuestDB tables detected, so the app has no QuestDB access. Tables used only "
            "inside shared libraries are not detected: republish with tables=[...]."
        )
    if st.get("reason"):
        lines.append(f"  stopped: {st['reason']}")
    if st.get("error"):
        lines.append("  error while running the notebook:\n" + st["error"])
    return "\n".join(lines)


def _wait_ready(apps, name, wait):
    deadline = time.time() + max(0, min(float(wait), 240))
    st = apps.status(name)
    while st["state"] == "starting" and time.time() < deadline:
        time.sleep(2)
        st = apps.status(name)
    return st


def t_app_list(ctx, args):
    apps = _apps(ctx)
    names = apps.visible(ctx.user)
    if not names:
        return {
            "text": "No published apps you can see. Publish one with app_publish.",
            "data": {"apps": []},
        }
    sums = [apps.summary(ctx.user, n) for n in names]
    mine = [s for s in sums if s["owner"] == ctx.user]
    others = [s for s in sums if s["owner"] != ctx.user]
    text = []
    if mine:
        text.append("Yours:\n" + "\n".join(_fmt_summary(s) for s in mine))
    if others:
        text.append(
            "Shared with you:\n"
            + "\n".join(
                f"{s['name']} ({s['title']}) by {s['owner']} - {s['state']} - {s['url']}"
                for s in others
            )
        )
    return {"text": "\n\n".join(text), "data": {"apps": sums}}


def t_app_publish(ctx, args):
    apps = _apps(ctx)
    a = apps.publish(
        ctx.user,
        args["name"],
        args["notebook"],
        title=args.get("title"),
        description=args.get("description"),
        viewers=args.get("viewers"),
        fields=args.get("fields"),
        include=args.get("include") or (),
        notes=args.get("notes"),
        tables=args.get("tables"),
    )
    st = _wait_ready(apps, a["name"], args.get("wait", 120))
    s = apps.summary(ctx.user, a["name"])
    head = {
        "running": f"Published {a['name']} v{a['current']}.",
        "starting": f"Published {a['name']} v{a['current']}; it is still starting (check app_status).",
        "error": f"Published {a['name']} v{a['current']}, but the notebook failed in the app server. Fix the "
        "notebook and publish again (or app_control rollback).",
    }.get(st["state"], "Published.")
    return {
        "text": head + "\n" + _fmt_summary(s),
        "data": {"app": s},
        "is_error": st["state"] == "error",
    }


def t_app_status(ctx, args):
    apps = _apps(ctx)
    name = args["name"]
    if not apps.can_view(ctx.user, name):
        raise ToolError(f"no app named {name!r} that you can see")
    s = apps.summary(ctx.user, name)
    text = _fmt_summary(s)
    if s["can_manage"]:
        text += "\n  versions: " + ", ".join(
            f"v{v['n']} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(v['created']))}"
            + (f" ({v['notes']})" if v["notes"] else "")
            for v in s["versions"][-8:]
        )
    return {"text": text, "data": {"app": s}}


def t_app_logs(ctx, args):
    apps = _apps(ctx)
    apps.need_manage(ctx.user, args["name"])
    out = apps.logs(args["name"], args.get("lines", 200))
    return out[-20000:] or "(no output yet)"


def t_app_control(ctx, args):
    apps = _apps(ctx)
    name, action = args["name"], args["action"]
    apps.need_manage(ctx.user, name)
    if action in ("start", "restart"):
        apps.deploy(name)
    elif action == "stop":
        apps.stop(name, "stopped by its owner")
        return f"{name} stopped. Viewers see it as stopped until it is started again."
    elif action == "rollback":
        apps.rollback(name, int(args["version"]) if args.get("version") else None)
    else:
        raise ToolError("action: start, stop, restart or rollback")
    st = _wait_ready(apps, name, args.get("wait", 60))
    return {"text": _fmt_summary(apps.summary(ctx.user, name)), "is_error": st["state"] == "error"}


def t_app_settings(ctx, args):
    apps = _apps(ctx)
    apps.need_manage(ctx.user, args["name"])
    apps.settings(args["name"], args.get("title"), args.get("description"), args.get("viewers"))
    return _fmt_summary(apps.summary(ctx.user, args["name"]))


def t_app_delete(ctx, args):
    apps = _apps(ctx)
    apps.need_manage(ctx.user, args["name"])
    apps.delete(args["name"])
    return f"Deleted {args['name']} (its server and every version)."


NAME = {
    "type": "string",
    "description": "app name: lower case letters, digits, '-' (3-32), e.g. btc-desk",
}
VIEWERS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "who may open it besides the owner and admins: 'group:<qdb group>', 'user:<name>' or 'all' "
    "(every signed-in user). Omit to keep the current list (new apps: owner only).",
}

tools.register(
    "app_list",
    "List published apps: yours (state, version, what they show, page URL) and those shared "
    "with you.",
    t_app_list,
    read_only=True,
    requires="apps",
)
tools.register(
    "app_publish",
    """Publish a notebook as an always-on app (like a Deephaven Enterprise persistent
query): its own server runs the notebook and shows its top-level tables, figures and deephaven.ui components to the
viewers you choose, as live pages in the portal. Publishing again creates a new version and restarts the app.
The app reads QuestDB under its own identity, only the `tables` it uses (never more than you may read). Run the notebook in your own server first; waits until the app is up and
reports errors from the app server.""",
    t_app_publish,
    properties={
        "name": NAME,
        "notebook": {"type": "string", "description": "notebook path (relative to notebooks/)"},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "viewers": VIEWERS,
        "fields": {
            "type": "array",
            "items": {"type": "string"},
            "description": "variables to show (default: every top-level table/figure/ui component)",
        },
        "include": {
            "type": "array",
            "items": {"type": "string"},
            "description": "other notebook files the notebook imports (copied next to it, importable)",
        },
        "tables": {
            "type": "array",
            "items": {"type": "string"},
            "description": "QuestDB tables/views the app reads (default: the ones the notebook names). The app gets its "
            "own token for exactly these, never your full access",
        },
        "notes": {"type": "string", "description": "what changed in this version"},
        "wait": {
            "type": "integer",
            "description": "seconds to wait for the app to come up (default 120)",
        },
    },
    required=("name", "notebook"),
    requires="apps",
)
tools.register(
    "app_status",
    "State of a published app: running / starting / error (with the traceback from the app "
    "server) / stopped, its version, what it shows, its page and versions.",
    t_app_status,
    properties={"name": NAME},
    required=("name",),
    read_only=True,
    requires="apps",
)
tools.register(
    "app_logs",
    "Recent console output of a published app's server (owner/admin).",
    t_app_logs,
    properties={"name": NAME, "lines": {"type": "integer", "description": "default 200"}},
    required=("name",),
    read_only=True,
    requires="apps",
)
tools.register(
    "app_control",
    "start, stop, restart (picks up a rebuilt image and fresh data) or rollback (to "
    "`version`, default the previous one) a published app.",
    t_app_control,
    properties={
        "name": NAME,
        "action": {"type": "string", "enum": ["start", "stop", "restart", "rollback"]},
        "version": {"type": "integer"},
        "wait": {"type": "integer"},
    },
    required=("name", "action"),
    requires="apps",
)
tools.register(
    "app_settings",
    "Change a published app's title, description or viewers. A changed viewer list restarts a running "
    "app with a new key (old viewer sessions end); title and description do not.",
    t_app_settings,
    properties={
        "name": NAME,
        "title": {"type": "string"},
        "description": {"type": "string"},
        "viewers": VIEWERS,
    },
    required=("name",),
    idempotent=True,
    requires="apps",
)
tools.register(
    "app_delete",
    "Delete a published app: stops its server and removes every version. Ask the user first.",
    t_app_delete,
    properties={"name": NAME},
    required=("name",),
    destructive=True,
    requires="apps",
)
