"""
A live table whose push connection was away for so long that the server cannot resend the missed rows
(`pubsub.max.pending.rows`). A short cut must lose nothing; after a long one a ring table must go on with new rows,
and an append-only and a TDS table (which must not have a hole) must fail instead of asking again for ever.

The QuestDB under test needs a small limit: start it with QDB_PUBSUB_MAX_PENDING_ROWS=1000. Deephaven reaches it
through a relay that this script runs inside the Deephaven process, so that only the push connection is cut.
Throwaway table `test_dh_overflow`; disposable containers only:

    DH_PORT=18000 QDB_HTTP_PORT=19000 uv run --no-project --with pydeephaven python resume_overflow.py
"""

import os
import sys
import time
from pathlib import Path

from pydeephaven import Session

# shared REST helper of the QuestDB plugin tests (QDB_HTTP / QDB_HOST + QDB_HTTP_PORT)
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "questdb/plugin/test"))
from _qdb import require_disposable, sql  # noqa: E402

T = "test_dh_overflow"
DH_PORT = int(os.environ.get("DH_PORT", "10000"))
require_disposable(DH_PORT)

RELAY = """
import socket, threading
class Relay:
    def __init__(self, port, target):
        self.port, self.target, self.conns, self.listener = port, target, [], None
        self.accepted = 0
    def open(self):
        s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.port)); s.listen(); self.listener = s
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()
    def _accept(self, s):
        while True:
            try:
                a, _ = s.accept()
                b = socket.create_connection(("questdb", self.target))
            except OSError:
                return
            self.accepted += 1
            self.conns += [a, b]
            for x, y in ((a, b), (b, a)):
                threading.Thread(target=self._copy, args=(x, y), daemon=True).start()
    def _copy(self, x, y):
        try:
            while d := x.recv(65536):
                y.sendall(d)
        except OSError:
            pass
        for s in (x, y):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass
    def cut(self):
        for s in [self.listener] + self.conns:
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            s.close()
        self.conns = []
ov_http, ov_push = Relay(19000, 9000), Relay(19010, 9010)
ov_http.open(); ov_push.open()
"""

total = 0


def insert(n):
    global total
    sql(
        f"insert into {T} select dateadd('u', x::int, now())::timestamp_ns, 'A', {total} + x from long_sequence({n})"
    )
    total += n


s = Session(host="localhost", port=DH_PORT)


def wait_for(condition, what, seconds=60):
    """poll from the client: the update graph does not cycle while a script runs"""
    error = None
    for _ in range(seconds * 2):
        try:
            s.run_script(f"assert {condition}")
            return
        except Exception as e:  # noqa: BLE001 -- not there yet
            error = e
            time.sleep(0.5)
    raise AssertionError(f"{what}: {error}")


sql(f"drop table if exists {T}")
sql(
    f"create table {T} (timestamp timestamp_ns, symbol symbol, seq long) timestamp(timestamp) partition by HOUR WAL"
)
insert(100)
time.sleep(2)
s.run_script(RELAY)
s.run_script(
    "import qdb_live\n"
    f"ov_ring = qdb_live.push_table('{T}', snapshot='5s', capacity=10000, host='127.0.0.1', port=19010)\n"
    f"ov_log = qdb_live.push_table('{T}', snapshot='ALL', capacity=None, host='127.0.0.1', port=19010)\n"
    f"ov_tds = qdb_live.tds_table('{T}', host='127.0.0.1', http_port=19000, port=19010)\n"
    "def ov_has(t, seq):\n"
    "    import deephaven.agg as a\n"
    "    r = t.agg_by([a.max_('seq')]).j_table\n"
    "    return r.size() == 1 and r.getColumnSource('seq').getLong(r.getRowSet().firstRowKey()) == seq\n"
    "def ov_failed(t):\n"
    "    return t.j_table.isFailed()"
)
wait_for("ov_log.size == 100 and ov_tds.size == 100", "the tables did not start")

s.run_script("ov_push.cut()")
insert(500)
s.run_script("ov_push.open()")
wait_for(f"ov_log.size == {total} and ov_tds.size == {total}", "rows lost after a short cut")
wait_for(f"ov_has(ov_ring, {total})", "the ring did not resume after a short cut")
print(f"short cut (500 rows): resumed, {total} rows exact")

s.run_script("ov_push.cut()")
insert(3000)
time.sleep(7)  # the ring's own 5 s snapshot must not hold them again
s.run_script("ov_push.open()")
wait_for("ov_failed(ov_log)", "the append-only table did not fail")
wait_for("ov_failed(ov_tds)", "the TDS table did not fail")
insert(10)
wait_for(f"not ov_failed(ov_ring) and ov_has(ov_ring, {total})", "the ring did not go on")
print("long cut (3000 rows): the ring goes on, append-only and TDS failed")

s.run_script("ov_before = ov_push.accepted")
time.sleep(20)
s.run_script("assert ov_push.accepted == ov_before, 'still reconnecting after the failure'")
print("no endless reconnecting")

s.run_script(
    f"qdb_live.push_close('{T}'); qdb_live.tds_close('{T}'); ov_push.cut(); ov_http.cut()\n"
    "del ov_ring, ov_log, ov_tds"
)
sql(f"drop table {T}")
print("ok")
