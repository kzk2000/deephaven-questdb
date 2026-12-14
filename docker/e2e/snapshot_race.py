"""
Hub regressions against a disposable QuestDB + qdb.pubsub plugin (throwaway tables `test_snap_*`):

H4  A SNAPSHOT under concurrent commits is one scan stamped with the txn its reader is pinned to.
    It used to re-scan up to 5 times (the applied txn always moved) while blocking the single
    pub/sub thread, so every other subscriber stalled. Checks: the snapshot subscriber ends up with
    every row exactly once (snapshot rows + live tail, no loss, no duplicate, count equal to
    QuestDB), and a bystander subscriber's largest gap while the snapshot runs stays small.
H3  The hub must not keep a TableReader checked out between polls (it pinned the table's txn and
    blocked partition purge): after traffic stops, reader_pool() shows no reader of the table in use.

    QDB_HTTP=http://127.0.0.1:19000 QDB_PUBSUB=127.0.0.1:19010 [QDB_CONTAINER=<docker name>] \
      python3 snapshot_race.py [preload_rows=300000]

Never point it at a production server. Requires questdb (the SDK) and pyarrow.
"""

import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

import numpy as np
import questdb

HTTP = os.environ.get("QDB_HTTP", "http://localhost:39000")
if HTTP.rstrip("/").endswith(":9000"):
    raise SystemExit("refusing the live QuestDB (:9000): point QDB_HTTP at the e2e stack")
PUBSUB = os.environ.get("QDB_PUBSUB", "localhost:39010")
if PUBSUB.endswith(":9010"):
    raise SystemExit("refusing the live pub/sub port (:9010): point QDB_PUBSUB at the e2e stack")
PRELOAD = int(sys.argv[1]) if len(sys.argv) > 1 else 300_000
T = "test_snap_race"
PASS = FAIL = 0


def ok(cond, what):
    global PASS, FAIL
    PASS += cond
    FAIL += not cond
    print(("PASS  " if cond else "FAIL  ") + what)


def sql(q):
    with urllib.request.urlopen(HTTP + "/exec?query=" + urllib.parse.quote(q), timeout=60) as r:
        d = json.loads(r.read())
    if "error" in d:
        raise RuntimeError(f"{q}: {d['error']}")
    return d.get("dataset", [])


def ilp(lines):
    req = urllib.request.Request(HTTP + "/write", data="".join(lines).encode(), method="POST")
    urllib.request.urlopen(req, timeout=60).read()


def wait_applied(timeout=60):
    for _ in range(timeout * 10):
        r = sql(f"select writerTxn, sequencerTxn from wal_tables() where name = '{T}'")
        if r and r[0][0] == r[0][1]:
            return
        time.sleep(0.1)
    raise RuntimeError("not applied")


class Sub(threading.Thread):
    """Reads a subscription: ids per row kind (op 3 = snapshot) and the arrival time of each batch."""

    def __init__(self, statement):
        super().__init__(daemon=True)
        self.statement = statement
        self.snap, self.live = [], []
        self.stop = False
        self.batch_times = []
        self.start()

    def run(self):
        try:
            db = questdb.connect(f"ws::addr={PUBSUB};")
            with db.query(self.statement) as res:
                for rb in res.iter_arrow():
                    t = time.time()
                    self.batch_times.append(t)
                    # columnar and cheap: keep the GIL free so the bystander's timing is honest
                    ids = rb.column("id").to_numpy(zero_copy_only=False)
                    ops = rb.column("qdb_op").to_numpy(zero_copy_only=False)
                    m = ops == 3
                    self.snap.append(ids[m])
                    self.live.append(ids[~m])
                    if self.stop:
                        return
        except Exception as e:  # noqa: BLE001
            self.error = str(e)

    def max_gap(self, lo, hi):
        ts = [t for t in self.batch_times if lo - 0.5 <= t <= hi + 0.5]
        return max((b - a for a, b in zip(ts, ts[1:])), default=0.0)


sql(f"drop table if exists {T}")
sql(
    f"create table {T} (ts timestamp, sym symbol, id long, px double) timestamp(ts) "
    "partition by hour wal dedup upsert keys(ts, id)"
)
now = time.time_ns()
SYMS = ["A", "B", "C", "D"]
for lo in range(0, PRELOAD, 50_000):
    ilp(
        f"{T},sym={SYMS[i % 4]} id={i}i,px={i}.5 {now - 10 * 60_000_000_000 + i * 1000}\n"
        for i in range(lo, min(lo + 50_000, PRELOAD))
    )
wait_applied()
print(f"preloaded {sql(f'select count() from {T}')[0][0]} rows")

counter = [PRELOAD]
stop = threading.Event()


def writer():
    """~30 commits/s of 3 rows, existing symbols only (so the hub resolves keys via the table)."""
    while not stop.is_set():
        n = counter[0]
        ilp(
            f"{T},sym={SYMS[(n + k) % 4]} id={n + k}i,px=1.5 {time.time_ns() + k}\n"
            for k in range(3)
        )
        counter[0] += 3
        time.sleep(0.03)


w = threading.Thread(target=writer, daemon=True)
w.start()

print("--- H4: snapshot under concurrent commits")
bystander = Sub(f"SUBSCRIBE {T}")
time.sleep(3)
t0 = time.time()
snapper = Sub(f"SUBSCRIBE {T} SNAPSHOT 15m")
deadline = time.time() + 120
while sum(len(a) for a in snapper.snap) < PRELOAD and time.time() < deadline:
    time.sleep(0.05)
t1 = time.time()
time.sleep(3)
stop.set()
w.join()
wait_applied()
time.sleep(3)
bystander.stop = snapper.stop = True
total = sql(f"select count() from {T}")[0][0]
snapper.snap = np.concatenate(snapper.snap) if snapper.snap else np.array([], dtype=np.int64)
snapper.live = np.concatenate(snapper.live) if snapper.live else np.array([], dtype=np.int64)
got = list(snapper.snap) + list(snapper.live)
print(
    f"snapshot {len(snapper.snap)} rows in {t1 - t0:.2f} s; live tail {len(snapper.live)}; "
    f"table {total}; bystander max gap during snapshot {bystander.max_gap(t0, t1):.3f} s"
)
ok(len(snapper.snap) >= PRELOAD, f"snapshot returned the preloaded rows ({len(snapper.snap)})")
ok(
    len(got) == len(set(got)),
    f"no row twice (snapshot + live): {len(got) - len(set(got))} duplicates",
)
ok(len(got) == total, f"rows received == rows in QuestDB ({len(got)} vs {total})")
ok(set(got) == set(range(total)), "every id 0..N-1 received")
if os.environ.get(
    "QDB_CONTAINER"
):  # the hub logs one line per snapshot: it must have been one pinned scan
    import subprocess

    log = subprocess.run(
        ["docker", "logs", os.environ["QDB_CONTAINER"]], capture_output=True, text=True
    )
    lines = [
        x for x in (log.stdout + log.stderr).splitlines() if f"pubsub snapshot [table={T}" in x
    ]
    ok(
        bool(lines) and all("pinned=true" in x and "scans=1" in x for x in lines),
        f"hub log: one pinned scan per snapshot ({lines[-1:] or 'no line'})",
    )
gap = bystander.max_gap(t0, t1)
ok(gap < 2.0, f"bystander max gap during snapshot {gap:.3f} s < 2 s")

print("--- H3: no reader of the table stays checked out between polls")
stop.clear()
w = threading.Thread(target=writer, daemon=True)
w.start()
time.sleep(3)
stop.set()
w.join()
wait_applied()
time.sleep(2)
busy = sql(
    f"select current_txn, owner_thread_id from reader_pool() where table_name = '{T}' "
    "and owner_thread_id is not null"
)
ok(not busy, f"no reader in use while subscribed and idle ({busy})")

sql(f"drop table if exists {T}")
print(f"passed={PASS} failed={FAIL}")
sys.exit(1 if FAIL else 0)
