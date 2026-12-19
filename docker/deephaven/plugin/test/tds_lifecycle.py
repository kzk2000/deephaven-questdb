"""Lifecycle of a Java TDS table against a disposable QuestDB + Deephaven (audit A7 / A8 / A22 / A23).

Throwaway tables `test_tds_life*` (created and dropped here). Checks, in one Deephaven session:
  - a live table receives rows; the same call returns the same instance, other options another one (A22)
  - a QuestDB restart is a short outage: the table recovers by itself, rows arriving after it are in (A7)
  - more late rows than max_late_rows fail the table in Deephaven, its stream stops resubscribing, its fold
    timer is gone, and tds_table again returns a working table (A7)
  - DROP + CREATE of the table does the same (A8)
  - push_close(table, symbols) closes only the subscriptions made with that filter (A23)
Needs the container names to restart QuestDB and the host name Deephaven reaches it by:

    DH_PORT=39301 QDB_HTTP=http://127.0.0.1:39300 QDB_CONTAINER=audit-dh-qdb QDB_NET_HOST=audit-dh-qdb \\
        uv run --no-project --with pydeephaven --with pyarrow python tds_lifecycle.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from pydeephaven import Session

QDB = os.environ.get("QDB_HTTP", "http://localhost:9000")
DH_PORT = int(os.environ.get("DH_PORT", "10000"))
CONTAINER = os.environ["QDB_CONTAINER"]  # the disposable QuestDB container to restart
HOST = os.environ["QDB_NET_HOST"]  # its name as the Deephaven container sees it
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "questdb/plugin/test"))
from _qdb import require_disposable  # noqa: E402

require_disposable(QDB, DH_PORT)
ok_all = True


def q(s):
    d = json.load(
        urllib.request.urlopen(QDB + "/exec?" + urllib.parse.urlencode({"query": s}), timeout=30)
    )
    if "error" in d:
        raise RuntimeError(f"{s}: {d['error']}")
    return d.get("dataset")


def ok(cond, what):
    global ok_all
    ok_all &= bool(cond)
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)


def create(t):
    q(f"drop table if exists {t}")
    q(
        f"create table {t} (timestamp timestamp_ns, symbol symbol, v double) timestamp(timestamp) "
        "partition by hour wal"
    )


def ins(t, n=1, ago_ms=0):
    for i in range(n):
        q(f"insert into {t} values (dateadd('T', -{ago_ms}, now()), 'S', {i})")


s = Session(host="localhost", port=DH_PORT)
s.run_script("""
import qdb_live
import jpy
from deephaven import new_table
from deephaven.column import string_col
Tds = jpy.get_type("qdb.deephaven.tds.QuestDbTds")
def ev(expr):
    return new_table([string_col("v", [str(expr)])])
def fold_threads():
    ts = jpy.get_type("java.lang.Thread").getAllStackTraces().keySet().toArray()
    return sum(1 for t in ts if t.getName().startswith("qdb-tds-fold-test_tds_life"))
""")


def ev(expr, tries=1):
    for _ in range(tries):
        s.run_script(f"ev_r = ev({expr})")
        v = s.open_table("ev_r").to_arrow().column("v")[0].as_py()
        if v not in ("False", "0") or tries == 1:
            return v
        time.sleep(1)
    return v


def wait_for(expr, want, secs=30):
    for _ in range(secs):
        if ev(expr) == want:
            return True
        time.sleep(1)
    return ev(expr) == want


def opts(t, **kw):
    extra = "".join(f", {k}={v}" for k, v in kw.items())
    return f"qdb_live.tds_table('{t}', host='{HOST}', history_seconds=60{extra})"


T = "test_tds_life"
create(T)
ins(T, 3)
s.run_script(f"lt = {opts(T)}\nlt_same = {opts(T)}\nlt_other = {opts(T, stream_watermark=False)}")
ok(wait_for("lt.j_table.size()", "3"), "normal: the 3 history rows are in the live table")
ok(
    ev("lt._j_tds.equals(lt_same._j_tds)") == "True",
    "A22: the same arguments return the same instance",
)
ok(
    ev("lt._j_tds.equals(lt_other._j_tds)") == "False",
    "A22: another option returns another instance",
)
ins(T, 2)
ok(wait_for("lt.j_table.size()", "5"), "normal: pushed rows arrive")

# short outage: a QuestDB restart recovers by itself
subprocess.run(["docker", "restart", "-t", "20", CONTAINER], check=True, capture_output=True)
for _ in range(60):
    try:
        q("select 1")
        break
    except Exception:
        time.sleep(1)
time.sleep(3)
ins(T, 2)
ok(wait_for("lt.j_table.size()", "7", 90), "A7: after a QuestDB restart the table resumes (7 rows)")
ok(ev("lt.j_table.isFailed()") == "False", "A7: a short outage does not fail the table")
ok(ev("Tds.of('" + T + "') is not None") == "True", "the instance is still registered")

# too many late rows: the table fails visibly and stops resubscribing
s.run_script("Tds.closeTable('" + T + "')\nlt = lt_same = lt_other = None")
ok(wait_for("fold_threads()", "0", 10), "tds_close: fold timers of closed instances are gone")
T2 = "test_tds_life_late"
create(T2)
ins(T2, 1)
T5 = "test_tds_life_late_idle"  # the same failure, on a table nobody has read yet
create(T5)
ins(T5, 1)
s.run_script(f"lt2 = {opts(T2, max_late_rows=1)}\nlt5 = {opts(T5, max_late_rows=1)}")
ev("lt2.j_table.size()")  # a table in use: its listeners hear the failure
time.sleep(4)
ins(T5, 1)
time.sleep(1)
ins(T5, 4, ago_ms=1500)
ins(T2, 1)  # newest pushed stamp = now: the watermark moves up to it
time.sleep(1)
ins(
    T2, 4, ago_ms=1500
)  # older than the newest row (the watermark), newer than the history: late rows, more than 1
ok(
    wait_for("lt2.j_table.isFailed()", "True", 20),
    "A7: more than max_late_rows late rows fail the table in Deephaven",
)
ok(
    wait_for("Tds.of('" + T5 + "') is None", "True", 20),
    "A7: an idle table's instance left the registry too",
)
try:
    ev("lt5.j_table.size()")
    ok(False, "A7: a never-read table fails when first used")
except Exception as e:
    ok(True, "A7: a never-read table fails when first used (" + str(e).splitlines()[0][:60] + ")")
ok(ev("Tds.of('" + T2 + "') is None") == "True", "A7: the failed instance left the registry")
ok(wait_for("fold_threads()", "0", 10), "A7: its fold timer is released")
time.sleep(12)  # a retrying stream would have resubscribed (every 8 s) by now
s.run_script(f"lt2b = {opts(T2, max_late_rows=1)}")
ins(T2, 1)
ok(wait_for("lt2b.j_table.size() >= 2", "True", 20), "A7: tds_table again returns a working table")
ok(ev("lt2b.j_table.isFailed()") == "False", "A7: the new table is not failed")
s.run_script("Tds.closeTable('" + T2 + "')\nlt2 = lt2b = None")

# drop + recreate
T3 = "test_tds_life_drop"
create(T3)
ins(T3, 3)
s.run_script(f"lt3 = {opts(T3)}")
ok(wait_for("lt3.j_table.size()", "3"), "A8: the table is live before the drop")
create(T3)
ins(T3, 2)
ok(
    wait_for("lt3.j_table.isFailed()", "True", 30),
    "A8: the old table fails visibly after a drop and recreate",
)
ok(ev("Tds.of('" + T3 + "') is None") == "True", "A8: the old instance left the registry")
ok(wait_for("fold_threads()", "0", 10), "A8: its fold timer is released")
s.run_script(f"lt3b = {opts(T3)}")
ok(
    wait_for("lt3b.j_table.size()", "2"),
    "A8: tds_table again returns a working table with the new rows",
)
ins(T3, 1)
ok(wait_for("lt3b.j_table.size()", "3"), "A8: and it ticks")
s.run_script("Tds.closeTable('" + T3 + "')\nlt3 = lt3b = None")

# push registry: close only the subscriptions of one filter
T4 = "test_tds_life_push"
create(T4)
ins(T4, 1)
s.run_script(f"""
pa_ = qdb_live.push_table('{T4}', snapshot=None, capacity=0, host='{HOST}', symbols=['A'])
pb_ = qdb_live.push_table('{T4}', snapshot=None, capacity=0, host='{HOST}', symbols=['B'])
""")
time.sleep(2)
ok(
    ev(f"qdb_live.push_close('{T4}', symbols=['A'])") == "1",
    "A23: push_close closes only the subscription with that filter",
)
ok(
    ev(f"qdb_live.push_live('{T4}')") == "True",
    "A23: the other filter's subscription is still live",
)
ok(ev(f"qdb_live.push_close('{T4}', symbols=['B'])") == "1", "A23: and closes on its own filter")
s.run_script("pa_ = pb_ = None")

s.run_script("Tds.closeTable('" + T5 + "')\nlt5 = None")
for t in (T, T2, T3, T4, T5):
    q(f"drop table if exists {t}")
print("PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
