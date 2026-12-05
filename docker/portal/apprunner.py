"""The Application Mode script of a published app, and the .app file that registers it."""

import json

STATUS_FILE = "/tmp/qdb-app/status.json"

# Application Mode script: runs the frozen notebook in the app's scope, exports what it built.
RUNNER = r"""
import json as _qa_json, os as _qa_os, time as _qa_time, traceback as _qa_tb
_qa_status = {"started": _qa_time.time(), "ok": False, "fields": []}

def _qa_kind(v):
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

def _qa_write():
    _qa_os.makedirs(_qa_os.path.dirname(@STATUS@), exist_ok=True)
    with open(@STATUS@ + ".tmp", "w") as f:
        _qa_json.dump(_qa_status, f)
    _qa_os.replace(@STATUS@ + ".tmp", @STATUS@)

try:
    with open("/qdb-app/notebook.py") as _qa_f:
        _qa_src = _qa_f.read()
    exec(compile(_qa_src, @SOURCE@, "exec"), globals())
    from deephaven.appmode import get_app_state as _qa_state
    _qa_app = _qa_state()
    _qa_want = @FIELDS@
    for _qa_k, _qa_v in list(globals().items()):
        if _qa_k.startswith("_") or (_qa_want and _qa_k not in _qa_want):
            continue
        _qa_kd = _qa_kind(_qa_v)
        if _qa_kd is None:
            continue
        _qa_app[_qa_k] = _qa_v
        _qa_d = {"name": _qa_k, "kind": _qa_kd}
        if _qa_kd == "table":
            try:
                _qa_d["rows"], _qa_d["refreshing"] = int(_qa_v.size), bool(_qa_v.is_refreshing)
            except Exception:
                pass
        _qa_status["fields"].append(_qa_d)
    _qa_missing = [f for f in (_qa_want or []) if f not in [d["name"] for d in _qa_status["fields"]]]
    if _qa_missing:
        raise NameError("not created by the notebook (or not a table/figure/ui component): " + ", ".join(_qa_missing))
    if not _qa_status["fields"]:
        raise ValueError("the notebook created no tables, figures or ui components at top level")
    _qa_status["ok"] = True
except BaseException:
    _qa_lines = _qa_tb.format_exc().splitlines(True)
    _qa_status["error"] = "".join(l for l in _qa_lines if "/qdb-app/run.py" not in l)[-8000:]
_qa_status["ready"] = _qa_time.time()
_qa_write()
"""


def runner_script(source_name, fields):
    return (
        RUNNER.replace("@STATUS@", json.dumps(STATUS_FILE))
        .replace("@SOURCE@", json.dumps(source_name))
        .replace("@FIELDS@", repr([str(f) for f in fields] if fields else None))
    )


def app_file(name, title):
    return (
        f"type=script\nscriptType=python\nenabled=true\nid=qdb.app.{name}\nname={title or name}\n"
        "file_0=run.py\n"
    )
