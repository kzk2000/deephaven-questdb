"""
Client recovery: the Deephaven subscription must resubscribe and resume after QuestDB ends the
stream (ALTER here), without loss or duplicates, and the stats must show it.

Also checks the subscription registry and the schema check on resubscribe:
  * `QuestDb.blink` calls share one live subscription; `QuestDb.ring` / `appendOnly` start their own, so a
    re-run gets its snapshot rows; a closed subscription is dropped from the registry and the next call
    starts a new one
  * an ALTER ADD COLUMN while subscribed: the resubscribe's first batch already carries rows and the new
    column, which is matched by name (rows stay exact); an ALTER DROP COLUMN ends in a "schema ... changed"
    problem, never in misread columns

Throwaway table `test_dh_resume` (created and dropped here; never a live table). Run from the host
against a running stack (Deephaven :10000 anonymous, QuestDB :9000/:9009) or, with the env below,
against disposable containers (Deephaven whose host `questdb` is the disposable QuestDB):

    uv run --no-project --with pydeephaven --with pandas python resume.py
    DH_PORT=18000 QDB_HTTP_PORT=19000 uv run ... python resume.py   (ILP: the HTTP port + 9, or QDB_ILP_PORT)
"""

import os
import socket
import sys
import time
from pathlib import Path

from pydeephaven import Session

# shared REST helper of the QuestDB plugin tests (QDB_HTTP / QDB_HOST + QDB_HTTP_PORT)
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "questdb/plugin/test"))
from _qdb import ILP_PORT, require_disposable, sql  # noqa: E402

T = "test_dh_resume"
DH_PORT = int(os.environ.get("DH_PORT", "10000"))
require_disposable(DH_PORT)  # (_qdb already refused the default QuestDB ports; ILP = HTTP port + 9)


def send(sock, lo, hi):
    sock.sendall("".join(f"{T},grp=a seq={i}i {time.time_ns()}\n" for i in range(lo, hi)).encode())
    time.sleep(0.5)


sql(f"drop table if exists {T}")
sql(f"create table {T} (ts timestamp_ns, grp symbol, seq long) timestamp(ts) partition by HOUR WAL")
s = Session(host="localhost", port=DH_PORT)
s.run_script(
    "import jpy\n"
    "from deephaven.table import Table\n"
    "from deephaven.stream import blink_to_append_only\n"
    f"sub_resume = jpy.get_type('qdb.deephaven.QuestDbSubscription').start('questdb', 9010, '{T}', 'ALL', 0)\n"
    "t_resume = blink_to_append_only(Table(j_table=sub_resume.table()))\n"
    "t_resume_n = t_resume.agg_by([__import__('deephaven').agg.count_('N'), __import__('deephaven').agg.count_distinct('D = seq'), __import__('deephaven').agg.sum_('S = seq')])"
)
sock = socket.create_connection(("localhost", ILP_PORT))
send(sock, 0, 300)
sql(f"alter table {T} add column extra double")  # ends every stream on the table
send(sock, 300, 600)
time.sleep(4)  # the client waits 1 s before resubscribing
send(sock, 600, 900)
for _ in range(20):
    row = s.open_table("t_resume_n").to_arrow().to_pylist()
    if row and row[0]["N"] >= 900:
        break
    time.sleep(1)
print("deephaven rows/distinct:", row)

# the ALTER ADD COLUMN above made the resubscribe's first batch carry rows and a new column: no misread values
assert row and row[0]["N"] == 900 and row[0]["D"] == 900, (
    "lost or duplicated rows after the stream ended"
)
assert row[0]["S"] == sum(range(900)), f"values misread after ALTER ADD COLUMN: sum {row[0]['S']}"
s.run_script(
    "assert sub_resume.resubscribes.get() >= 1 and sub_resume.lastProblem is None, str(sub_resume.lastProblem)"
)
print("add column: exact, resubscribes counted")


# ---- registry. blink shares; ring / appendOnly start their own subscription (snapshot on a re-run);
# a closed subscription leaves the registry
def wait_rows(var, n, what):
    """poll from the client: the update graph does not cycle while a script runs"""
    for _ in range(60):
        try:
            s.run_script(f"assert {var}.size() >= {n}")
            return
        except Exception:  # noqa: BLE001 -- not there yet
            time.sleep(0.5)
    raise AssertionError(what)


s.run_script(
    "Q = jpy.get_type('qdb.deephaven.QuestDb')\n"
    f"b1 = Q.blink('questdb', 9010, '{T}', 'ALL')\n"
    f"b2 = Q.blink('questdb', 9010, '{T}', 'ALL')\n"
    "assert b1.equals(b2), 'blink calls of one key should share a table'\n"
    f"r1 = Q.ring('questdb', 9010, '{T}', 'ALL', 5000)"
)
wait_rows("r1", 900, "first ring did not get the snapshot")
s.run_script(f"r2 = Q.ring('questdb', 9010, '{T}', 'ALL', 5000)")
wait_rows("r2", 900, "a second ring (notebook re-run) got no snapshot")
s.run_script(
    f"s1 = Q.subscription('questdb', 9010, '{T}', 'ALL', 0)\n"
    "s1.close()\n"
    f"s2 = Q.subscription('questdb', 9010, '{T}', 'ALL', 0)\n"
    "assert not s2.equals(s1) and not s2.isClosed(), 'a closed subscription must not be handed out again'\n"
    "s2.close()\n"
    f"assert Q.close('{T}') == 2, 'the two ring subscriptions should be registered (closed ones not)'\n"
    f"assert Q.close('{T}') == 0\n"
    "del r1, r2, b1, b2, s1, s2"
)
print("registry: blink shared, ring re-run gets the snapshot, closed ones are dropped")
s.run_script("sub_resume.close()\ndel t_resume_n\ndel t_resume\ndel sub_resume")
sql(f"drop table {T}")

# ---- ALTER DROP COLUMN: the resubscribe must say so, not misread the batch
T2 = "test_dh_resume2"
sql(f"drop table if exists {T2}")
sql(
    f"create table {T2} (ts timestamp_ns, grp symbol, a long, b long) timestamp(ts) partition by HOUR WAL"
)
s.run_script(
    f"sub_drop = jpy.get_type('qdb.deephaven.QuestDbSubscription').start('questdb', 9010, '{T2}', 'ALL', 0)"
)
sock.sendall("".join(f"{T2},grp=a a={i}i,b={i}i {time.time_ns()}\n" for i in range(50)).encode())
time.sleep(1)
sql(f"alter table {T2} drop column b")
sock.sendall("".join(f"{T2},grp=a a={i}i {time.time_ns()}\n" for i in range(50, 100)).encode())
for _ in range(30):
    try:
        s.run_script(
            "assert sub_drop.lastProblem is not None and 'schema' in sub_drop.lastProblem, str(sub_drop.lastProblem)"
        )
        break
    except Exception:  # noqa: BLE001 -- not yet
        time.sleep(1)
else:
    raise AssertionError("ALTER DROP COLUMN was not reported by the subscription")
print("drop column: reported as a schema problem")
s.run_script("sub_drop.close()\ndel sub_drop")
sql(f"drop table {T2}")
print("OK")
