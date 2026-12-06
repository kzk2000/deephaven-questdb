"""Tools: the server itself (status, start, restart, stop) and code (run Python in the server's
console scope through ``dhexec``, run a notebook, list variables, peek at a table)."""

import json
import time

from notebooks import norm_path
from tools import ToolError, tool
from tools_notebooks import PATH


def fmt_var(d):
    s = f"{d['name']} ({d.get('kind') or d['type'].split('.')[-1]}"
    if d.get("kind") == "table":
        s += f", {d.get('rows', '?'):,} rows" if isinstance(d.get("rows"), int) else ""
        s += ", live" if d.get("refreshing") else ", static"
        cols = d.get("columns") or []
        if cols:
            shown = ", ".join(f"{n} {t.split('.')[-1]}" for n, t in cols[:12])
            s += f"; columns: {shown}" + (f", … {len(cols) - 12} more" if len(cols) > 12 else "")
    return s + ")"


def fmt_run(res):
    if res.get("status") == "running":
        return res["message"]
    parts = []
    if res.get("output"):
        parts.append("Output:\n" + res["output"].rstrip())
    if "value" in res:
        v = res["value"]
        parts.append("Value: " + (fmt_var(v) if isinstance(v, dict) else v))
    if res.get("error"):
        parts.append("Error:\n" + res["error"].rstrip())
    for key, label in (("created", "Created"), ("changed", "Changed")):
        if res.get(key):
            parts.append(f"{label}: " + "; ".join(fmt_var(d) for d in res[key]))
    if res.get("removed"):
        parts.append("Removed: " + ", ".join(res["removed"]))
    if not parts:
        parts.append("Done (no output).")
    if res.get("seconds") is not None:
        parts.append(f"({res['seconds']} s)")
    return "\n".join(parts)


def displayable(res):
    """Variables the chat UI can show live (tables, figures, ui) from a run result."""
    out = []
    for d in (res.get("created") or []) + (res.get("changed") or []):
        if d.get("kind") in ("table", "figure", "ui", "partitioned_table"):
            out.append({"name": d["name"], "kind": d["kind"], "rows": d.get("rows")})
    return out


@tool(
    "server_status",
    "Status of your Deephaven server: running or not, resources, data access groups.",
    read_only=True,
    idempotent=True,
)
def _server_status(ctx, args):
    st = ctx.app.servers.status(ctx.user)
    u = ctx.user_obj
    st.pop("psk", None)
    st.pop("port", None)
    st["groups"] = u.groups
    st["memory"] = u.mem
    st["cpus"] = u.cpus
    st["url"] = ctx.app.servers.public_url(ctx.user)
    return {"text": json.dumps(st, indent=1, default=str), "data": st}


@tool(
    "server_control",
    "Start, restart or stop your Deephaven server. Restart clears every variable in "
    "the console (notebook files are kept); use it only when the server is stuck or the user asks.",
    {"action": {"type": "string", "enum": ["start", "restart", "stop"]}},
    ["action"],
    destructive=True,
)
def _server_control(ctx, args):
    a = args["action"]
    s = ctx.app.servers
    flags = s.state.setdefault(ctx.user, {})
    if a in ("start", "restart"):
        flags.pop("stopped_by_user", None)
    if a in ("restart", "stop"):
        s.stop(ctx.user)
        ctx.app.executor.reset(ctx.user)
    if a == "stop":
        flags["stopped_by_user"] = True
        return "Server stopped."
    s.ensure(ctx.user)
    deadline = time.time() + 90
    while time.time() < deadline:
        if s.status(ctx.user)["state"] == "ready":
            return f"Server {'restarted' if a == 'restart' else 'running'}."
        time.sleep(2)
    return "Server starting (not ready after 90 s; check server_status in a moment)."


@tool(
    "run_code",
    "Run Python in your Deephaven server's console scope, the same scope as the IDE console: "
    "variables you create appear in the user's Panels. Prints and a trailing expression are returned, "
    "plus the variables created, changed or removed (tables with row counts and columns).",
    {
        "code": {"type": "string"},
        "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 600, "default": 120},
    },
    ["code"],
)
def _run_code(ctx, args):
    res = ctx.app.executor.run(ctx.user, "run", args["code"], timeout=args.get("timeout_seconds"))
    return {
        "text": fmt_run(res),
        "data": {"display": displayable(res), "run_id": res.get("run_id")},
        "is_error": not res.get("ok", False),
    }


@tool(
    "run_notebook",
    "Run a notebook file in your server's console scope (like the IDE's Run All).",
    {
        "path": PATH,
        "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 600, "default": 180},
    },
    ["path"],
)
def _run_notebook(ctx, args):
    text = ctx.app.notebooks.read(ctx.user, args["path"])
    if text is None:
        raise ToolError(f"no such notebook: {norm_path(args['path'])}")
    res = ctx.app.executor.run(ctx.user, "run", text, timeout=args.get("timeout_seconds") or 180)
    return {
        "text": fmt_run(res),
        "data": {"display": displayable(res), "run_id": res.get("run_id")},
        "is_error": not res.get("ok", False),
    }


@tool(
    "run_result",
    "Result of a run that was still running when run_code / run_notebook returned.",
    {"run_id": {"type": "string"}},
    ["run_id"],
    read_only=True,
)
def _run_result(ctx, args):
    res = ctx.app.executor.result(ctx.user, args["run_id"])
    if res.get("status") == "running":
        return "Still running."
    return {
        "text": fmt_run(res),
        "data": {"display": displayable(res)},
        "is_error": not res.get("ok", False),
    }


@tool(
    "list_variables",
    "Variables in your server's console scope: tables (rows, live or static, columns), "
    "figures, ui components and plain values.",
    read_only=True,
    idempotent=True,
)
def _list_variables(ctx, args):
    res = ctx.app.executor.run(ctx.user, "vars")
    if not res.get("ok"):
        raise ToolError(res.get("error") or "failed")
    v = res.get("variables") or []
    return {
        "text": "\n".join(fmt_var(d) for d in v) if v else "No variables.",
        "data": {"variables": v},
    }


@tool(
    "peek_table",
    "Rows of a table in your server's console scope (default: the last 20).",
    {
        "name": {"type": "string"},
        "rows": {"type": "integer", "minimum": 1, "maximum": 500, "default": 20},
        "tail": {
            "type": "boolean",
            "default": True,
            "description": "Last rows (true) or first rows.",
        },
        "columns": {"type": "array", "items": {"type": "string"}},
        "where": {"type": "string", "description": 'Deephaven filter, e.g. "symbol == `BTC-USD`".'},
    },
    ["name"],
    read_only=True,
    idempotent=True,
)
def _peek_table(ctx, args):
    res = ctx.app.executor.run(ctx.user, "peek", arg=args)
    if not res.get("ok"):
        raise ToolError(res.get("error") or "failed")
    return {
        "text": fmt_var(res["table"]) + "\n" + (res.get("text") or "(no rows)"),
        "data": {"display": [{"name": args["name"], "kind": "table"}]},
    }
