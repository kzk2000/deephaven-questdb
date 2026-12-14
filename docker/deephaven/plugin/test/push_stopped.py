"""Regression: a push subscription that stopped for good (column retyped) can be replaced.

Throwaway table `test_push_stopped` (created and dropped here). A blink push table on it gets rows;
`ALTER COLUMN TYPE` stops it for good (one ERROR, by design); `qdb_live.push_live` turns False;
`push_table` again returns a live subscription that receives new rows (what the crossarb dashboard
does on a re-run). Run against a Deephaven with the push jar whose QuestDB is the same server:

    DH_PORT=39100 QDB_HTTP=http://127.0.0.1:39000 \\
        uv run --no-project --with pydeephaven --with pyarrow python push_stopped.py
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from pydeephaven import Session

QDB = os.environ.get("QDB_HTTP", "http://localhost:9000")
DH_PORT = int(os.environ.get("DH_PORT", "10000"))
# refuse the stack's default (live) ports: see docker/questdb/plugin/test/_qdb.py
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "questdb/plugin/test"))
from _qdb import require_disposable  # noqa: E402

require_disposable(QDB, DH_PORT)
T = "test_push_stopped"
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
    print(("PASS  " if cond else "FAIL  ") + what)


def insert(v):
    q(f"insert into {T} values (now(), 'S', {v})")


q(f"drop table if exists {T}")
q(
    f"create table {T} (timestamp timestamp_ns, symbol symbol, v double) timestamp(timestamp) partition by hour wal"
)
s = Session(host="localhost", port=DH_PORT)
s.run_script(f"""
import qdb_live
from deephaven import new_table
from deephaven.column import string_col
ps_t = qdb_live.push_table("{T}", snapshot=None, capacity=0)
from deephaven import agg
ps_c = qdb_live.push_table("{T}", snapshot=None, capacity=None)
def ps_live():
    return new_table([string_col("v", [str(qdb_live.push_live("{T}"))])])
""")
time.sleep(2)
insert(1.0)
time.sleep(3)
s.run_script("ps_s = ps_live()\nps_cn = ps_c.agg_by([agg.count_('n')])")
ok(s.open_table("ps_s").to_arrow().column("v")[0].as_py() == "True", "subscription live")
ok(s.open_table("ps_cn").to_arrow().column("n")[0].as_py() == 1, "row pushed")
q(f"alter table {T} alter column v type float")
insert(2.0)
for _ in range(30):
    time.sleep(1)
    s.run_script("ps_s = ps_live()")
    if s.open_table("ps_s").to_arrow().column("v")[0].as_py() == "False":
        break
ok(
    s.open_table("ps_s").to_arrow().column("v")[0].as_py() == "False",
    "stopped for good after the retype: push_live False",
)
s.run_script(
    f"ps_t2 = qdb_live.push_table('{T}', snapshot=None, capacity=0)\nps_c2 = qdb_live.push_table('{T}', snapshot=None, capacity=None)"
)
time.sleep(2)
insert(3.0)
time.sleep(3)
s.run_script("ps_s = ps_live()\nps_cn2 = ps_c2.agg_by([agg.count_('n')])")
ok(
    s.open_table("ps_s").to_arrow().column("v")[0].as_py() == "True",
    "a new push_table call is live again",
)
ok(
    s.open_table("ps_cn2").to_arrow().column("n")[0].as_py() == 1,
    "the new subscription receives new rows",
)
s.run_script(
    f"qdb_live._QuestDb.close('{T}')\nps_t = ps_t2 = ps_c = ps_c2 = ps_s = ps_cn = ps_cn2 = None"
)
q(f"drop table {T}")
print("PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
