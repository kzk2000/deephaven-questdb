"""The tool registry behind the portal chat and the MCP endpoint (one registry, so both behave
the same), and the call wrapper that logs every call.

Every tool acts as the signed-in user, on that user's own server and data. The tools live in
``tools_run`` (server, code), ``tools_notebooks`` and ``tools_questdb``; ``apps_tools`` adds the
published-app tools. Each registers itself with ``@tool`` / ``register()`` when imported, and
``app.py`` imports them all.
"""

import json
import re
import time


class ToolError(Exception):
    """A failure the model should see as the tool's result (not a crash)."""


TOOLS = {}


def tool(
    name,
    description,
    properties=None,
    required=(),
    read_only=False,
    destructive=False,
    idempotent=False,
    title=None,
    requires=None,
):
    def deco(fn):
        TOOLS[name] = {
            "name": name,
            "title": title or name.replace("_", " ").capitalize(),
            "description": description.strip(),
            "input_schema": {
                "type": "object",
                "properties": properties or {},
                "required": list(required),
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": read_only,
                "destructiveHint": destructive,
                "idempotentHint": idempotent,
                "openWorldHint": False,
            },
            "handler": fn,
            "requires": requires,  # an optional App service (e.g. "apps"): hidden when it is off
        }
        return fn

    return deco


def available(app):
    """The tools this portal offers (optional services that are off are left out)."""
    return [
        t
        for t in TOOLS.values()
        if not t["requires"] or getattr(app, t["requires"], None) is not None
    ]


def register(name, description, handler, **kw):
    tool(name, description, **kw)(handler)


def call(ctx, name, args):
    """Run a tool: {"text": str, "data": dict, "is_error": bool}. Every call is logged with its
    outcome (ok, error, unknown tool, bad arguments, exception) and counts as activity for the
    idle sweep, so a failing client is visible and keeps its server alive like a working one."""

    def done(out, outcome=None):
        ctx.log(name, args, out, outcome)
        return out

    def fail(text, outcome):
        return done({"text": text, "data": {}, "is_error": True}, outcome)

    t = TOOLS.get(name) if isinstance(name, str) else None
    try:
        args = dict(args or {})
    except (TypeError, ValueError):
        args = {}
        return fail("arguments must be an object", "bad-arguments")
    if t is None:
        return fail(f"unknown tool {name}", "unknown-tool")
    missing = [k for k in t["input_schema"]["required"] if k not in args]
    if missing:
        return fail(f"missing argument(s): {', '.join(missing)}", "bad-arguments")
    try:
        out = t["handler"](ctx, args)
    except ToolError as e:
        return fail(str(e), "error")
    except Exception as e:  # report, do not crash the chat or the MCP session
        return fail(f"{type(e).__name__}: {e}", f"exception {type(e).__name__}")
    if isinstance(out, str):
        out = {"text": out}
    out.setdefault("data", {})
    out.setdefault("is_error", False)
    return done(out)


class Context:
    """Who is calling and the portal's services."""

    def __init__(self, app, user, via):
        self.app, self.user, self.via = app, user, via  # via: "chat" | "mcp"

    @property
    def user_obj(self):
        u = self.app.users.get(self.user)
        if u is None:
            raise ToolError("you have no data access (no qdb-* group); ask an administrator")
        return u

    def log(self, name, args, out, outcome=None):
        self.app.servers.state.setdefault(self.user, {})["last_tool"] = time.time()  # idle sweep
        brief = {
            str(k)[:40]: "***"
            if SECRET_KEY.search(str(k))
            else (v if not isinstance(v, str) or len(v) < 80 else v[:77] + "...")
            for k, v in args.items()
        }
        outcome = outcome or ("error" if out.get("is_error") else "ok")
        label = re.sub(r"[^\w.-]", "?", str(name))[:60]
        print(
            f"tool {self.via} {self.user} {label} {json.dumps(brief, default=str)[:300]} -> "
            f"{outcome}",
            flush=True,
        )


SECRET_KEY = re.compile(r"token|secret|password|passwd|api_?key|authorization|credential", re.I)
