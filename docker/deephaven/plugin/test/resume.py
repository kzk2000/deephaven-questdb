"""
Client recovery: the Deephaven subscription must resubscribe and resume after QuestDB ends the
stream (ALTER here), without loss or duplicates, and the stats must show it.

Throwaway table `test_dh_resume` (created and dropped here; never a live table). Run from the host
against a running stack (Deephaven :10000 anonymous, QuestDB :9000/:9009):

    uv run --no-project --with pydeephaven --with pandas python resume.py
"""

import socket
import time
import urllib.parse
import urllib.request

from pydeephaven import Session

T = "test_dh_resume"


def sql(q):
    return urllib.request.urlopen("http://localhost:9000/exec?query=" + urllib.parse.quote(q), timeout=30).read()


def send(sock, lo, hi):
    sock.sendall("".join(f"{T},k=a seq={i}i {time.time_ns()}\n" for i in range(lo, hi)).encode())
    time.sleep(0.5)


sql(f"drop table if exists {T}")
sql(f"create table {T} (ts timestamp_ns, k symbol, seq long) timestamp(ts) partition by HOUR WAL")
s = Session(host="localhost", port=10000)
s.run_script(
    "import qdb_java\n"
    f"t_resume = qdb_java.push_table('{T}', snapshot='ALL', capacity=None)\n"
    "t_resume_n = t_resume.agg_by([__import__('deephaven').agg.count_('N'), __import__('deephaven').agg.count_distinct('D = seq')])"
)
sock = socket.create_connection(("localhost", 9009))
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
sql(f"drop table {T}")
s.run_script("del t_resume_n\ndel t_resume")
assert row and row[0]["N"] == 900 and row[0]["D"] == 900, "lost or duplicated rows after the stream ended"
print("OK")
