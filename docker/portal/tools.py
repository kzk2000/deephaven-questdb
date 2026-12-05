"""What Claude can do with a user's Deephaven server: the tools behind the portal chat and the MCP
endpoint (one registry, so both behave the same).

Every tool acts as the signed-in user, on that user's own server and data:

* notebooks: list / read / write / edit / history / restore / delete files in the server's
  notebook folder (``/data/storage/notebooks``, the IDE's File Explorer), through the Docker
  archive API, so it works whether the server runs or not. Every overwrite keeps the previous
  content in ``/data/storage/.qdb-history`` (outside the File Explorer); restore brings it back.
* code: run Python in the server's console scope (``dhexec``), run a notebook, list variables,
  peek at a table.
* QuestDB: list the tables the user may read and run read-only SQL, with the user's own QuestDB
  token, so QuestDB's grants decide (the same as in their notebooks).
* the server itself: status, start, restart, stop.

``register()`` adds more tools (published apps add theirs).
"""

import hashlib
import io
import json
import posixpath
import re
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = "/data/storage/notebooks"
HISTORY = "/data/storage/.qdb-history/notebooks"
KEEP_VERSIONS = 30
MAX_FILE = 1 << 20  # notebooks the tools read or write: 1 MiB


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


# ---------------------------------------------------------------------------------- notebooks


def norm_path(path, write=False):
    p = (path or "").strip().replace("\\", "/").lstrip("/")
    if p.startswith("notebooks/"):
        p = p[len("notebooks/") :]
    p = posixpath.normpath(p) if p else ""
    if p in (".", ""):
        if write:
            raise ToolError("give a file name, e.g. analysis/btc_vwap.py")
        return ""
    parts = p.split("/")
    if any(x in ("..", "") or x.startswith(".") for x in parts):
        raise ToolError(
            f"bad path {path!r}: relative to the notebooks folder, no '..' or hidden parts"
        )
    if write and parts[0] == "shared":
        raise ToolError(
            "notebooks/shared is the read-only repo copy; write your own file (e.g. "
            f"{parts[-1]}) instead"
        )
    return p


class NotebookStore:
    def __init__(self, docker, servers):
        self.docker, self.servers = docker, servers

    def _container(self, user):
        name = self.servers.name(user)
        if self.docker.inspect(name) is None:
            raise ToolError(
                "your Deephaven server does not exist yet: start it first (server_control start)"
            )
        return name

    def _members(self, container, path, limit=5000):
        """(TarInfo, ...) of a directory tree, contents skipped (streamed)."""
        out = []
        with self.docker.archive_stream(container, path) as r:
            with tarfile.open(fileobj=r, mode="r|") as tar:
                for m in tar:
                    out.append(m)
                    if len(out) >= limit:
                        break
        return out

    def _owner(self, container):
        try:
            with self.docker.archive_stream(container, ROOT) as r:
                with tarfile.open(fileobj=r, mode="r|") as tar:
                    m = tar.next()
                    return (m.uid, m.gid) if m else (0, 0)
        except FileNotFoundError:
            return 0, 0

    def list(self, user, path=""):
        c = self._container(user)
        rel = norm_path(path)
        try:
            members = self._members(c, posixpath.join(ROOT, rel) if rel else ROOT)
        except FileNotFoundError:
            if rel:
                raise ToolError(f"no such folder: {rel}") from None
            return []
        base = posixpath.basename(ROOT if not rel else rel)
        entries = []
        for m in members:
            name = m.name
            name = name[len(base) :].lstrip("/") if name.startswith(base) else name
            if not name or any(x.startswith(".") for x in name.split("/")):
                continue
            entries.append(
                {
                    "path": posixpath.join(rel, name) if rel else name,
                    "dir": m.isdir(),
                    "size": m.size if m.isfile() else None,
                    "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(m.mtime)),
                }
            )
        return sorted(entries, key=lambda e: e["path"])

    def read(self, user, path, container=None):
        c = container or self._container(user)
        rel = norm_path(path, write=False)
        if not rel:
            raise ToolError("give a file name")
        try:
            raw = self.docker.get_archive(c, posixpath.join(ROOT, rel), max_bytes=MAX_FILE + 65536)
        except FileNotFoundError:
            return None
        except ValueError:
            raise ToolError(f"{rel} is larger than {MAX_FILE >> 10} KiB") from None
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            m = tar.next()
            if m is None or not m.isfile():
                raise ToolError(f"{rel} is a folder")
            data = tar.extractfile(m).read()
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise ToolError(f"{rel} is not a text file") from None

    def _put(self, c, rel_paths_and_bytes, base=ROOT):
        uid, gid = self._owner(c)
        buf = io.BytesIO()
        now = int(time.time())
        made = set()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for rel, data in rel_paths_and_bytes:
                parts = rel.split("/")
                for i in range(1, len(parts)):
                    d = "/".join(parts[:i])
                    if d not in made:
                        made.add(d)
                        ti = tarfile.TarInfo(d)
                        ti.type, ti.mode, ti.mtime, ti.uid, ti.gid = (
                            tarfile.DIRTYPE,
                            0o755,
                            now,
                            uid,
                            gid,
                        )
                        tar.addfile(ti)
                ti = tarfile.TarInfo(rel)
                ti.size, ti.mode, ti.mtime, ti.uid, ti.gid = len(data), 0o644, now, uid, gid
                tar.addfile(ti, io.BytesIO(data))
        try:
            self.docker.put_archive(c, base, buf.getvalue())
        except Exception as e:
            if getattr(e, "status", None) != 404 or base in ("/", ""):
                raise
            # the folder does not exist yet (server never started): create it from its parent
            parent, leaf = posixpath.split(base)
            self._put(c, [(leaf + "/" + r, d) for r, d in rel_paths_and_bytes], base=parent)

    def write(self, user, path, content, via="claude"):
        c = self._container(user)
        rel = norm_path(path, write=True)
        data = content.encode("utf-8")
        if len(data) > MAX_FILE:
            raise ToolError(f"notebook too large ({len(data)} bytes; limit {MAX_FILE})")
        old = self.read(user, rel, container=c)
        if old is not None and old.encode("utf-8") == data:
            return {"path": rel, "changed": False, "previous_version": None}
        version = None
        files = [(rel, data)]
        if old is not None:
            version = (
                time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                + "-"
                + hashlib.sha256(old.encode()).hexdigest()[:8]
            )
            self._put(c, [(f"{rel}/{version}", old.encode("utf-8"))], base=HISTORY)
        self._put(c, files)
        self._prune(c, rel)
        return {
            "path": rel,
            "changed": True,
            "created": old is None,
            "previous_version": version,
            "bytes": len(data),
        }

    def history(self, user, path):
        c = self._container(user)
        rel = norm_path(path)
        try:
            members = self._members(c, posixpath.join(HISTORY, rel))
        except FileNotFoundError:
            return []
        return sorted((posixpath.basename(m.name) for m in members if m.isfile()), reverse=True)

    def restore(self, user, path, version):
        c = self._container(user)
        rel = norm_path(path, write=True)
        if not re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", version or ""):
            raise ToolError("version: one of the names notebook_history lists")
        try:
            raw = self.docker.get_archive(
                c, posixpath.join(HISTORY, rel, version), max_bytes=MAX_FILE + 65536
            )
        except FileNotFoundError:
            raise ToolError(f"no version {version} of {rel}") from None
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            m = tar.next()
            data = tar.extractfile(m).read().decode("utf-8")
        return self.write(user, rel, data)

    def delete(self, user, path):
        c = self._container(user)
        rel = norm_path(path, write=True)
        old = self.read(user, rel, container=c)
        if old is None:
            raise ToolError(f"no such notebook: {rel}")
        version = (
            time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            + "-"
            + hashlib.sha256(old.encode()).hexdigest()[:8]
        )
        self._put(c, [(f"{rel}/{version}", old.encode("utf-8"))], base=HISTORY)
        code, out = self.docker.exec_run(c, ["rm", "-f", "--", posixpath.join(ROOT, rel)])
        if code != 0:
            raise ToolError(f"could not delete {rel} (is your server running?): {out.strip()}")
        return {"path": rel, "kept_as_version": version}

    def _prune(self, c, rel):
        try:
            members = self._members(c, posixpath.join(HISTORY, rel))
        except FileNotFoundError:
            return
        versions = sorted(posixpath.basename(m.name) for m in members if m.isfile())
        old = versions[:-KEEP_VERSIONS]
        if old:
            try:
                self.docker.exec_run(
                    c, ["rm", "-f", "--"] + [posixpath.join(HISTORY, rel, v) for v in old]
                )
            except Exception:
                pass  # server stopped: pruned next time


# ------------------------------------------------------------------------------------ QuestDB

# A pre-filter for questdb_query (first keyword, no ';'), not the security boundary: QuestDB's own
# grants for the user's token decide what is readable, and only service accounts hold `insert`.
READ_ONLY_SQL = re.compile(
    r"^\s*(select|with|show|explain|describe|tables\s*\(|table_columns\s*\(|"
    r"table_partitions\s*\(|materialized_views\s*\(|wal_tables\s*\()",
    re.I,
)


def strip_sql_comments(sql):
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    return re.sub(r"--[^\n]*", " ", sql).strip()


class QuestDb:
    """QuestDB REST (/exec) as a user: the portal mints the same short-lived token the user's
    server holds, so QuestDB's grants decide what the query may read."""

    def __init__(self, cfg, mint):
        self.base = f"http://{cfg.questdb_host}:9000"
        self.cfg, self.mint = cfg, mint

    def query(self, user, sql, limit=100, timeout=30):
        token, _ = self.mint(self.cfg.jwt_secret, user.name, user.groups, 120)
        params = urllib.parse.urlencode({"query": sql, "limit": f"0,{int(limit)}", "count": "true"})
        req = urllib.request.Request(
            f"{self.base}/exec?{params}", headers={"Authorization": f"Bearer {token}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
                return {"error": body.get("error") or str(body), "position": body.get("position")}
            except ValueError:
                return {"error": f"HTTP {e.code}"}
        except OSError as e:
            return {"error": f"QuestDB unreachable: {e}"}


def fmt_rows(res, max_width=40):
    cols = [c["name"] for c in res.get("columns") or []]
    rows = res.get("dataset") or []

    def cell(v):
        s = json.dumps(v) if isinstance(v, (list, dict)) else ("" if v is None else str(v))
        return s if len(s) <= max_width else s[: max_width - 1] + "…"

    table = [cols] + [[cell(v) for v in r] for r in rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(cols))]
    lines = ["  ".join(v.ljust(widths[i]) for i, v in enumerate(r)).rstrip() for r in table]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(lines)


# --------------------------------------------------------------------------------- formatting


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


# -------------------------------------------------------------------------------------- tools

PATH = {
    "type": "string",
    "description": "Notebook path relative to the notebooks folder, e.g. "
    "'analysis/btc_vwap.py'. 'shared/...' is the read-only repo copy.",
}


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
    "notebook_list",
    "List notebook files (path, size, last modified) in your server's notebook folder, "
    "the same files the Deephaven IDE's File Explorer shows.",
    {"path": {"type": "string", "description": "Sub-folder (default: all)."}},
    read_only=True,
    idempotent=True,
)
def _notebook_list(ctx, args):
    entries = ctx.app.notebooks.list(ctx.user, args.get("path", ""))
    files = [e for e in entries if not e["dir"]]
    if not files:
        return {"text": "No notebooks yet.", "data": {"entries": []}}
    lines = [f"{e['path']}  ({e['size']:,} bytes, {e['modified']} UTC)" for e in files[:500]]
    if len(files) > 500:
        lines.append(f"... and {len(files) - 500} more")
    return {"text": "\n".join(lines), "data": {"entries": files}}


@tool(
    "notebook_read",
    "Read a notebook file.",
    {"path": PATH},
    ["path"],
    read_only=True,
    idempotent=True,
)
def _notebook_read(ctx, args):
    text = ctx.app.notebooks.read(ctx.user, args["path"])
    if text is None:
        raise ToolError(f"no such notebook: {norm_path(args['path'])}")
    return {"text": text if text else "(empty file)", "data": {"path": norm_path(args["path"])}}


@tool(
    "notebook_write",
    "Create or overwrite a notebook file with the full content. The previous content "
    "is kept as a version (notebook_history / notebook_restore). For small changes to an existing "
    "file prefer notebook_edit.",
    {"path": PATH, "content": {"type": "string", "description": "The complete file content."}},
    ["path", "content"],
)
def _notebook_write(ctx, args):
    r = ctx.app.notebooks.write(ctx.user, args["path"], args["content"])
    if not r["changed"]:
        return {"text": f"{r['path']}: unchanged.", "data": r}
    msg = f"{'Created' if r.get('created') else 'Saved'} {r['path']} ({r['bytes']:,} bytes)."
    if r.get("previous_version"):
        msg += f" Previous content kept as version {r['previous_version']}."
    msg += (
        " If it is open in the Deephaven IDE, the user should close and reopen it (an open editor tab "
        "keeps its old text and would save it back)."
    )
    return {"text": msg, "data": r}


@tool(
    "notebook_edit",
    "Replace text in a notebook: old_text must occur exactly once (or set replace_all). "
    "Keeps the previous content as a version.",
    {
        "path": PATH,
        "old_text": {"type": "string"},
        "new_text": {"type": "string"},
        "replace_all": {"type": "boolean", "default": False},
    },
    ["path", "old_text", "new_text"],
)
def _notebook_edit(ctx, args):
    store = ctx.app.notebooks
    text = store.read(ctx.user, args["path"])
    if text is None:
        raise ToolError(f"no such notebook: {norm_path(args['path'])}")
    n = text.count(args["old_text"])
    if n == 0:
        raise ToolError(
            "old_text not found (it must match exactly, whitespace included); read the file first"
        )
    if n > 1 and not args.get("replace_all"):
        raise ToolError(f"old_text occurs {n} times; give more context or set replace_all")
    new = (
        text.replace(args["old_text"], args["new_text"])
        if args.get("replace_all")
        else text.replace(args["old_text"], args["new_text"], 1)
    )
    r = store.write(ctx.user, args["path"], new)
    return {
        "text": f"Edited {r['path']} ({n if args.get('replace_all') else 1} replacement(s)); previous "
        f"content kept as version {r.get('previous_version')}.",
        "data": r,
    }


@tool(
    "notebook_history",
    "Saved versions of a notebook (newest first), kept on every write by these tools.",
    {"path": PATH},
    ["path"],
    read_only=True,
    idempotent=True,
)
def _notebook_history(ctx, args):
    v = ctx.app.notebooks.history(ctx.user, args["path"])
    return {"text": "\n".join(v) if v else "No saved versions.", "data": {"versions": v}}


@tool(
    "notebook_restore",
    "Restore a saved version of a notebook (the current content becomes a version too).",
    {"path": PATH, "version": {"type": "string"}},
    ["path", "version"],
)
def _notebook_restore(ctx, args):
    r = ctx.app.notebooks.restore(ctx.user, args["path"], args["version"])
    return {"text": f"Restored {r['path']} to {args['version']}.", "data": r}


@tool(
    "notebook_delete",
    "Delete a notebook (its content is kept as a version, so notebook_restore can bring "
    "it back). Needs the server running.",
    {"path": PATH},
    ["path"],
    destructive=True,
)
def _notebook_delete(ctx, args):
    r = ctx.app.notebooks.delete(ctx.user, args["path"])
    return {"text": f"Deleted {r['path']} (kept as version {r['kept_as_version']}).", "data": r}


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


@tool(
    "questdb_tables",
    "QuestDB tables and views you may read (your grants), with their columns.",
    read_only=True,
    idempotent=True,
)
def _questdb_tables(ctx, args):
    u = ctx.user_obj
    q = ctx.app.questdb
    res = q.query(
        u,
        "SELECT table_name, designatedTimestamp, partitionBy FROM tables() ORDER BY table_name",
        limit=500,
    )
    if res.get("error"):
        raise ToolError(f"QuestDB: {res['error']}")
    out = []
    for name, ts, part in res.get("dataset") or []:
        probe = q.query(u, f'SELECT * FROM "{name}" LIMIT 0', limit=1)
        if probe.get("error"):
            continue  # not granted
        cols = ", ".join(f"{c['name']} {c['type']}" for c in probe.get("columns") or [])
        out.append({"table": name, "timestamp": ts, "partition_by": part, "columns": cols})
    if not out:
        return {"text": "You may read no QuestDB table.", "data": {"tables": []}}
    return {
        "text": "\n".join(
            f"{t['table']} (ts {t['timestamp']}, {t['partition_by']}): {t['columns']}" for t in out
        ),
        "data": {"tables": out},
    }


@tool(
    "questdb_query",
    "Run a read-only SQL query (SELECT / WITH / SHOW / EXPLAIN / DESCRIBE, QuestDB dialect: "
    "SAMPLE BY, LATEST ON, ...) on QuestDB as the user; returns up to `limit` rows.",
    {
        "sql": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
    },
    ["sql"],
    read_only=True,
    idempotent=True,
)
def _questdb_query(ctx, args):
    sql = strip_sql_comments(args["sql"]).rstrip(";").strip()
    if not READ_ONLY_SQL.match(sql) or ";" in sql:
        raise ToolError("only one read-only statement (SELECT, WITH, SHOW, EXPLAIN, DESCRIBE)")
    res = ctx.app.questdb.query(ctx.user_obj, sql, limit=args.get("limit") or 100)
    if res.get("error"):
        raise ToolError(f"QuestDB: {res['error']}")
    n = len(res.get("dataset") or [])
    total = res.get("count", n)
    return {"text": fmt_rows(res) + f"\n({n} of {total} rows)", "data": {"rows": n, "count": total}}
