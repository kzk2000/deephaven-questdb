"""Run Python in a user's Deephaven server, in the same scope as their IDE console.

The portal connects to the user's server with pydeephaven (PSK auth, a "python" console
session) and sends one script per call. In Deephaven Community every console of a server shares
one script session, so variables created here appear in the user's IDE (Panels) right away, and
the server notifies open IDEs of the change as it does for any console command.

The script is ``WRAPPER`` around the user's code: it runs the code with stdout/stderr captured,
evaluates a trailing expression like a REPL, reports which variables were created, changed or
removed (with table sizes and columns), and writes that report as JSON to a file inside the
container (``RESULT_DIR``), which the portal then reads through the Docker API. Nothing is added
to the user's scope (the helper deletes itself).

There is no sandbox: the code runs as the Deephaven process of that user's container, with the
user's own rights (their files, their QuestDB token), exactly like code typed in the IDE console.
Only the user's own server is reachable: the target is ``dh-<user>``, taken from the caller.

``FakeExecutor`` (tests) runs the same wrapper in a local namespace.
"""

import concurrent.futures
import io
import json
import secrets
import tarfile
import threading
import time

RESULT_DIR = "/tmp/.qdb-assistant"
DEFAULT_LIMIT = 20_000  # characters of output returned to the model
PSK_AUTH = "io.deephaven.authentication.psk.PskAuthenticationHandler"

# Runs inside Deephaven's Python. Keep it dependency-free (deephaven modules imported lazily)
# and Python 3.9+ compatible.
WRAPPER = r"""
def _qdb_assistant(_G, _mode, _code, _arg, _path, _limit):
    import ast, contextlib, io, json, os, time, traceback

    def _kind(v):
        t = type(v)
        mod = getattr(t, "__module__", "") or ""
        name = mod + "." + t.__qualname__
        if mod.startswith("deephaven.table") and name.endswith(".Table"):
            return "table"
        if name.endswith("PartitionedTable"):
            return "partitioned_table"
        if mod.startswith("deephaven.plot") or name.endswith("DeephavenFigure"):
            return "figure"
        if mod.startswith("deephaven.ui"):
            return "ui"
        if mod.startswith("deephaven") and hasattr(v, "j_object"):
            return "widget"
        return None

    def _describe(n, v):
        d = {"name": n, "type": type(v).__module__ + "." + type(v).__qualname__, "kind": _kind(v)}
        if d["kind"] == "table":
            try:
                d["rows"] = int(v.size)
                d["refreshing"] = bool(v.is_refreshing)
                d["columns"] = [[c.name, str(getattr(c.data_type, "j_name", c.data_type))] for c in v.columns][:200]
            except Exception as e:
                d["error"] = str(e)
        return d

    def _public(g):
        out = {}
        for k, v in list(g.items()):
            if k.startswith("_") or k in ("In", "Out"):
                continue
            if type(v).__name__ in ("module", "function", "builtin_function_or_method", "type"):
                continue
            out[k] = v
        return out

    def _tb():
        import sys
        et, ev, tb = sys.exc_info()
        if isinstance(ev, SyntaxError):
            return "".join(traceback.format_exception_only(et, ev))
        frames = [f for f in traceback.extract_tb(tb)
                  if f.name != "_qdb_assistant" and not f.filename.endswith(("ast.py", "<string>"))]
        return ("Traceback (most recent call last):\n" + "".join(traceback.format_list(frames))
                + "".join(traceback.format_exception_only(et, ev)))

    def _clip(s):
        s = s or ""
        return s if len(s) <= _limit else s[:_limit] + "\n... [%d more characters]" % (len(s) - _limit)

    res = {"ok": True, "mode": _mode, "started": time.time()}
    buf = io.StringIO()
    try:
        if _mode == "run":
            before = {k: id(v) for k, v in _public(_G).items()}
            tree = ast.parse(_code, "<assistant>", "exec")
            last = None
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                last = ast.Expression(tree.body.pop().value)
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                try:
                    exec(compile(tree, "<assistant>", "exec"), _G)
                    if last is not None:
                        val = eval(compile(last, "<assistant>", "eval"), _G)
                        if val is not None:
                            res["value"] = _describe("_", val) if _kind(val) else _clip(repr(val))
                except BaseException:
                    res["ok"] = False
                    res["error"] = _tb()
            after = _public(_G)
            res["created"] = [_describe(k, v) for k, v in after.items() if k not in before]
            res["changed"] = [_describe(k, v) for k, v in after.items() if k in before and before[k] != id(v)]
            res["removed"] = [k for k in before if k not in after]
        elif _mode == "vars":
            res["variables"] = [_describe(k, v) for k, v in sorted(_public(_G).items())]
        elif _mode == "peek":
            a = json.loads(_arg)
            t = _G.get(a["name"])
            if t is None or _kind(t) != "table":
                raise ValueError("no table named %r in the console scope" % a["name"])
            res["table"] = _describe(a["name"], t)
            if a.get("where"):
                t = t.where(a["where"])
            if a.get("columns"):
                t = t.view(a["columns"])
            n = max(1, min(int(a.get("rows") or 20), 500))
            t = t.tail(n) if a.get("tail", True) else t.head(n)
            if t.is_refreshing:
                t = t.snapshot()
            from deephaven import pandas as _dhpd
            df = _dhpd.to_pandas(t)
            import pandas as _pd
            with _pd.option_context("display.max_columns", 50, "display.width", 250, "display.max_colwidth", 60):
                res["text"] = df.to_string(index=False)
        else:
            raise ValueError("unknown mode " + _mode)
    except BaseException:
        res["ok"] = False
        res["error"] = _tb()
    res["output"] = _clip(buf.getvalue())
    if "error" in res:
        res["error"] = _clip(res["error"])
    res["seconds"] = round(time.time() - res.pop("started"), 3)
    os.makedirs(os.path.dirname(_path), exist_ok=True)
    try:  # results older than an hour
        now = time.time()
        for f in os.listdir(os.path.dirname(_path)):
            p = os.path.join(os.path.dirname(_path), f)
            if now - os.path.getmtime(p) > 3600:
                os.remove(p)
    except OSError:
        pass
    with open(_path + ".tmp", "w") as f:
        json.dump(res, f, default=str)
    os.replace(_path + ".tmp", _path)


_qdb_assistant(globals(), @MODE@, @CODE@, @ARG@, @PATH@, @LIMIT@)
del _qdb_assistant
"""


def build_script(mode, code="", arg=None, path=None, limit=DEFAULT_LIMIT):
    """The script sent to Deephaven. json.dumps produces valid Python string literals."""
    return (
        WRAPPER.replace("@MODE@", json.dumps(mode))
        .replace("@ARG@", json.dumps(json.dumps(arg) if arg is not None else ""))
        .replace("@PATH@", json.dumps(path))
        .replace("@LIMIT@", str(int(limit)))
        .replace("@CODE@", json.dumps(code or ""))
    )  # last: the code may contain @...@


class NotReady(Exception):
    """The user's server is not running (yet)."""


class Executor:
    """Base: run(user, mode, ...) -> result dict (see WRAPPER)."""

    PENDING_TTL = 3600  # seconds a timed-out run's result stays fetchable
    PENDING_MAX = 256  # runs kept in all; the oldest go first
    PER_USER = (
        2  # runs of one user in flight (running or queued); more would starve the shared pool
    )
    MAX_TIMEOUT = 600

    def __init__(self, timeout=120):
        self.timeout = timeout
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=16, thread_name_prefix="dhexec"
        )
        self._pending = {}  # run_id -> (user, future, path, created); see _sweep
        self._plock = threading.Lock()
        self._inflight = {}  # user -> runs submitted and not finished (guarded by _plock)

    def _release(self, user):
        with self._plock:
            n = self._inflight.get(user, 0) - 1
            if n > 0:
                self._inflight[user] = n
            else:
                self._inflight.pop(user, None)

    def run(self, user, mode, code="", arg=None, timeout=None):
        timeout = min(max(timeout or self.timeout, 1), self.MAX_TIMEOUT)
        with self._plock:
            if self._inflight.get(user, 0) >= self.PER_USER:
                return {
                    "ok": False,
                    "error": f"{self.PER_USER} runs of yours are still in progress (one may be stuck); "
                    "wait for them, or restart your server to stop them",
                }
            self._inflight[user] = self._inflight.get(user, 0) + 1
        run_id = f"{int(time.time())}-{secrets.token_hex(4)}"
        path = f"{RESULT_DIR}/{run_id}.json"
        script = build_script(mode, code, arg, path)
        try:
            fut = self._pool.submit(self._execute, user, script, path)
        except BaseException:
            self._release(user)
            raise
        fut.add_done_callback(lambda _f: self._release(user))
        try:
            res = fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            with self._plock:
                self._sweep()
                self._pending[run_id] = (user, fut, path, time.monotonic())
            return {
                "ok": True,
                "status": "running",
                "run_id": run_id,
                "message": f"still running after {timeout} s; ask for run_result('{run_id}') later",
            }
        res["run_id"] = run_id
        return res

    def _sweep(self):
        """Forget abandoned runs (call with _plock held): older than PENDING_TTL, then the oldest
        beyond PENDING_MAX. A forgotten run keeps executing; only its result is dropped."""
        now = time.monotonic()
        for k in [k for k, p in self._pending.items() if now - p[3] > self.PENDING_TTL]:
            del self._pending[k]
        for k in sorted(self._pending, key=lambda k: self._pending[k][3])[
            : max(0, len(self._pending) - self.PENDING_MAX)
        ]:
            del self._pending[k]

    def result(self, user, run_id):
        with self._plock:
            self._sweep()
            p = self._pending.get(run_id)
            if p is None or p[0] != user:
                return {"ok": False, "error": f"unknown run {run_id}"}
            if not p[1].done():
                return {"ok": True, "status": "running", "run_id": run_id}
            self._pending.pop(run_id, None)
        res = p[1].result()
        res["run_id"] = run_id
        return res

    def _execute(self, user, script, path):
        raise NotImplementedError

    def reset(self, user):
        """Forget cached connections (server restarted)."""


class DeephavenExecutor(Executor):
    """Production: pydeephaven console session per user, result file read through Docker."""

    def __init__(self, servers, docker, timeout=120):
        super().__init__(timeout)
        self.servers, self.docker = servers, docker
        self._sessions = {}  # user -> (key, Session)
        self._locks = {}
        self._lock = threading.Lock()

    def _user_lock(self, user):
        with self._lock:
            return self._locks.setdefault(user, threading.Lock())

    def _session(self, user):
        try:
            from pydeephaven import Session
        except ImportError as e:  # the portal image installs it; local runs may not
            raise RuntimeError("pydeephaven is not installed in the portal image") from e
        c = self.docker.inspect(self.servers.name(user))
        if c is None or not c["State"].get("Running"):
            raise NotReady(
                "your Deephaven server is not running; start it first (server_control start)"
            )
        psk = c["Config"]["Labels"].get("io.qdb.portal.psk")
        nets = c["NetworkSettings"].get("Networks") or {}
        ip = (nets.get(self.servers.cfg.network) or {}).get("IPAddress") or self.servers.name(user)
        key = (c["Id"], c["State"].get("StartedAt"), psk)
        cached = self._sessions.get(user)
        if cached and cached[0] == key and cached[1].is_alive:
            return cached[1]
        if cached:
            try:
                cached[1].close()
            except Exception:
                pass
        try:
            s = Session(
                host=ip,
                port=10000,
                auth_type=PSK_AUTH,
                auth_token=psk,
                session_type="python",
                never_timeout=True,
            )
        except Exception as e:
            raise NotReady(
                f"your Deephaven server is starting or unreachable ({type(e).__name__}); try again shortly"
            ) from e
        self._sessions[user] = (key, s)
        return s

    def _execute(self, user, script, path):
        with self._user_lock(user):
            s = self._session(user)
            try:
                s.run_script(script)
            except Exception as e:
                # the wrapper catches the user's errors; this is a transport or wrapper failure
                self.reset(user)
                return {"ok": False, "error": f"Deephaven did not run the script: {e}"}
        return read_result(self.docker, self.servers.name(user), path)

    def reset(self, user):
        cached = self._sessions.pop(user, None)
        if cached:
            try:
                cached[1].close()
            except Exception:
                pass


def read_result(docker, container, path):
    raw = docker.get_archive(container, path, max_bytes=8 << 20)
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        for m in tar:
            if m.isfile():
                return json.loads(tar.extractfile(m).read())
    return {"ok": False, "error": "no result"}


class FakeExecutor(Executor):
    """Tests: the same wrapper in a local namespace per user (no Deephaven)."""

    def __init__(self, timeout=30):
        super().__init__(timeout)
        self.scopes = {}

    def _execute(self, user, script, path):
        import os
        import tempfile

        g = self.scopes.setdefault(user, {"__name__": "__main__"})
        local = os.path.join(tempfile.gettempdir(), "qdb-fake", user) + path
        exec(compile(script.replace(json.dumps(path), json.dumps(local)), "<string>", "exec"), g)
        with open(local) as f:
            return json.load(f)
