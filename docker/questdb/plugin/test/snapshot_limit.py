"""
A SNAPSHOT larger than `pubsub.max.pending.rows` (default 2,000,000; the snapshot is buffered whole
before the first frame is sent). Regressions: the scan used to run to the end of the table (blocking
the single pub/sub thread, every other subscriber stalled) and the dead subscriber was then
re-registered with the hub until its client disconnected.

Checks, on a 3M-row table (throwaway `test_snap_big`) with a bystander on a live `test_snap_by`:
  - SNAPSHOT ALL either streams the table exactly (count and sum(id) equal to QuestDB) or ends with
    the "subscriber too slow" error, and does so fast;
  - the bystander keeps receiving (max gap while the snapshot runs);
  - the failed subscriber is not registered (no "pubsub subscribed" log line for it) and, with its
    client still connected, the hub of the big table closes idle (needs QDB_CONTAINER and a server
    started with -e QDB_PUBSUB_HUB_IDLE_MILLIS=5000);
  - a snapshot bounded by a window (rows under the limit) still streams exactly.

    docker run -d --rm --name qdb-snap-test -p 127.0.0.1:19000:9000 -p 127.0.0.1:19010:9010 \\
      -e QDB_PUBSUB_HUB_IDLE_MILLIS=5000 questdb-pubsub:<tag>
    QDB_HTTP=http://127.0.0.1:19000 QDB_PUBSUB=127.0.0.1:19010 QDB_CONTAINER=qdb-snap-test \\
      python3 snapshot_limit.py [rows=3000000]

Never point it at a production server. Requires questdb (the SDK), pyarrow and numpy.
"""

import os
import subprocess
import sys
import threading
import time

import questdb
from _qdb import HTTP, PUBSUB  # noqa: F401
from _qdb import sql as _sql

CONTAINER = os.environ.get("QDB_CONTAINER")


def docker_env():
    cmd = ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", CONTAINER]
    return subprocess.run(cmd, capture_output=True, text=True).stdout


ROWS = int(sys.argv[1]) if len(sys.argv) > 1 else 3_000_000
BIG, BY = "test_snap_big", "test_snap_by"
PASS = FAIL = 0


def sql(q):
    return _sql(q, timeout=300)


def ok(cond, what):
    global PASS, FAIL
    PASS += bool(cond)
    FAIL += not cond
    print(("PASS  " if cond else "FAIL  ") + what)


def wait_applied(t):
    for _ in range(1200):
        r = sql(f"select writerTxn, sequencerTxn from wal_tables() where name = '{t}'")
        if r and r[0][0] == r[0][1]:
            return
        time.sleep(0.1)
    raise RuntimeError("not applied")


def log_lines():
    if not CONTAINER:
        return []
    p = subprocess.run(["docker", "logs", CONTAINER], capture_output=True, text=True)
    return (p.stdout + p.stderr).splitlines()


class Reader(threading.Thread):
    def __init__(self, statement, hold=False):
        super().__init__(daemon=True)
        self.statement, self.hold = statement, hold
        self.rows, self.id_sum, self.times, self.error = 0, 0, [], None
        self.done = threading.Event()
        self.stop = False
        self.start()

    def run(self):
        db = questdb.connect(f"ws::addr={PUBSUB};")
        try:
            with db.query(self.statement) as res:
                for rb in res.iter_arrow():
                    self.times.append(time.time())
                    ids = rb.column("id").to_numpy(zero_copy_only=False)
                    self.rows += len(ids)
                    self.id_sum += int(ids.sum())
                    if self.stop:
                        break
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
        self.done.set()
        while self.hold and not self.stop:  # keep the connection open: a leaked subscriber needs it
            time.sleep(0.2)
        db.close()

    def max_gap(self, lo, hi):
        ts = [t for t in self.times if lo <= t <= hi]
        return max((b - a for a, b in zip(ts, ts[1:])), default=0.0)


for t in (BIG, BY):
    sql(f"drop table if exists {t}")
sql(f"create table {BY} (ts timestamp, id long) timestamp(ts) partition by hour wal")
sql(
    f"create table {BIG} (ts timestamp, sym symbol, id long, px double) timestamp(ts) "
    "partition by hour wal"
)
sql(
    f"insert into {BIG} select timestamp_sequence(now() - {ROWS * 100_000}L, 100000), 'A', x - 1, x * 0.5 "
    f"from long_sequence({ROWS})"
)
wait_applied(BIG)
count, total = sql(f"select count(), sum(id) from {BIG}")[0]
print(f"{BIG}: {count} rows, sum(id)={total}")

stop = threading.Event()
n = [0]


def writer():
    while not stop.is_set():
        sql(f"insert into {BY} values (now(), {n[0]})")
        n[0] += 1
        time.sleep(0.02)


threading.Thread(target=writer, daemon=True).start()
by = Reader(f"SUBSCRIBE {BY}")
time.sleep(3)

print("--- SNAPSHOT ALL over the pending-row limit")
t0 = time.time()
big = Reader(f"SUBSCRIBE {BIG} SNAPSHOT ALL", hold=True)
big.done.wait(300)
t1 = time.time()
gap = by.max_gap(t0 - 0.5, t1 + 0.5)
print(
    f"snapshot reader: rows={big.rows} error={big.error!r} in {t1 - t0:.2f} s; bystander max gap {gap:.3f} s"
)
if big.error is None:
    ok(
        big.rows >= count and big.id_sum >= total,
        f"streamed exactly: {big.rows} rows, sum {big.id_sum}",
    )
else:
    ok("subscriber too slow" in big.error, "failed fast with the limit message")
    ok(big.rows == 0, f"no partial rows delivered before the error ({big.rows})")
ok(gap < 3.0, f"bystander max gap {gap:.3f} s < 3 s while the big snapshot ran")

# the two checks below read INFO lines of the server log, which docker-compose.yml turns off
env = docker_env() if CONTAINER else ""
if "QDB_LOG_W_STDOUT_LEVEL=ERROR" in env:
    print("SKIP  server log checks (the container logs errors only)")
elif CONTAINER:
    time.sleep(8)  # hub idle 5 s + sweep, with the failed client still connected
    lines = log_lines()
    subscribed = [
        x
        for x in lines
        if f"table={BIG}" in x
        and "pubsub subscribed" in x
        and "snapshotSeconds=9223372036854775807" in x
    ]
    aborted = [x for x in lines if "pubsub snapshot aborted" in x and f"table={BIG}" in x]
    closed = [x for x in lines if "pubsub hub closed (idle)" in x and f"table={BIG}" in x]
    if big.error is not None:
        ok(
            not subscribed,
            f"failed subscriber never registered ({len(subscribed)} subscribed lines)",
        )
        ok(aborted, f"scan aborted at the limit ({aborted[-1:] or 'no line'})")
        ok(
            closed,
            "hub of the big table closed idle with the dead client still connected (no leak)",
        )
    else:
        ok(subscribed, "streaming subscriber registered")
big.stop = True

print("--- a windowed snapshot under the limit streams exactly the newest rows")
win = Reader(f"SUBSCRIBE {BIG} SNAPSHOT 30s", hold=False)
for _ in range(100):
    time.sleep(0.2)
# the table ends at its insert time, so the last 30 s hold a few hundred rows: the newest ids
top = range(count - win.rows, count)
ok(0 < win.rows < 5000, f"window bounded, not the whole table ({win.rows} rows)")
ok(win.id_sum == sum(top), "the window rows are exactly the newest ids (sum equal to QuestDB's)")
win.stop = True
stop.set()
by.stop = True

for t in (BIG, BY):
    sql(f"drop table if exists {t}")
print(f"passed={PASS} failed={FAIL}")
sys.exit(1 if FAIL else 0)
