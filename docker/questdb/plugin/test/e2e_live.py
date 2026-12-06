"""
End-to-end check of the live-table logic against a real QuestDB + qdb.pubsub plugin.

Drives the production core (qdb_hybrid_core.LiveIndex/LiveFeed) and the repo's own qdb_prefix
(history counting) with list-backed rows: pushed rows come from the Python QuestDB SDK,
SQL goes over QuestDB's HTTP endpoint. Meanwhile ILP ingest writes new rows, late
rows (2-30 s old), exact re-sends and updates; a reader thread keeps re-reading random ranges
and checks that no position ever changes. At the end the table view must equal QuestDB.

    python3 e2e_live.py <seconds>
    QDB_HTTP=http://127.0.0.1:19000 QDB_PUBSUB=127.0.0.1:19010 python3 e2e_live.py 60   # another server

Requires questdb and pyarrow (the same pinned versions as make pytest).
"""

import json
import os
import random
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "data/deephaven/notebooks/lib"))
import questdb
import pyarrow as pa
import pyarrow.compute as pc
import qdb_prefix  # noqa: E402
from qdb_hybrid_core import OP_SNAPSHOT, OP_UPDATE, LiveFeed, LiveIndex, history_from_buckets, start_live  # noqa: E402

SECONDS = float(sys.argv[1])
T = "live_e2e"
SETTLE = 150_000  # 0.15 s in micros
HTTP = os.environ.get("QDB_HTTP", "http://localhost:9000")
PUBSUB = os.environ.get("QDB_PUBSUB", "localhost:9010")
URL = HTTP + "/exp?query="


def sql_rows(q):
    with urllib.request.urlopen(URL + urllib.parse.quote(q), timeout=30) as r:
        lines = r.read().decode().strip().split("\n")[1:]
    return [line.split(",") for line in lines if line]


def exec_sql(q):
    urllib.request.urlopen(HTTP + "/exec?query=" + urllib.parse.quote(q), timeout=30).read()


class Ops:
    """List rows {ts, id, val, seq, op}; key = (ts, id) = the table's dedup keys."""
    num_rows = staticmethod(len)
    concat = staticmethod(lambda parts: [r for p in parts for r in p])
    slice = staticmethod(lambda rows, lo, n: rows[lo:lo + n])
    split_ts = staticmethod(lambda rows, w: ([r for r in rows if r["ts"] < w], [r for r in rows if r["ts"] >= w]))
    drop_counted = staticmethod(lambda rows, w0, f0: [r for r in rows if not (r["ts"] < w0 and r["seq"] <= f0)])
    new_keys = staticmethod(lambda rows: [((r["ts"], r["id"]), r["ts"]) for r in rows if r["op"] in (0, OP_SNAPSHOT)])
    sort = staticmethod(lambda rows: sorted(rows, key=lambda r: (r["ts"], r["id"])))
    ts_range = staticmethod(lambda rows, lo, hi: [r for r in rows if lo <= r["ts"] < hi])
    as_history = staticmethod(lambda rows: rows)
    max_seq = staticmethod(lambda rows: max((r["seq"] for r in rows if r["seq"] is not None), default=None))
    live_ts = staticmethod(lambda rows, k: [r["ts"] for r in rows if r["op"] == 0][::max(1, len(rows) // k)][:k])

    @staticmethod
    def collapse(rows):
        first, last = {}, {}
        for r in rows:
            k = (r["ts"], r["id"])
            first.setdefault(k, r["op"])
            last[k] = r
        return [dict(r, op=first[k]) for k, r in last.items()]

    @staticmethod
    def exclude(rows, excl):
        left, out = dict(excl), []
        for r in rows:
            k = (r["ts"], r["id"])
            if left.get(k, 0) > 0:
                left[k] -= 1
            else:
                out.append(r)
        return out

    @staticmethod
    def fit(rows, n):
        return rows[:n] + [None] * max(0, n - len(rows)), max(0, len(rows) - n), max(0, n - len(rows))


def fetch_range(lo, hi):
    rows = sql_rows(f"select cast(ts as long), id, px from {T} where ts >= cast({lo} as timestamp) "
                    f"and ts < cast({hi} as timestamp)")
    return Ops.sort([{"ts": int(a), "id": int(b), "val": float(c), "seq": None, "op": 4} for a, b, c in rows])


def applied_txn():
    return int(sql_rows(f"select writerTxn from wal_tables() where name = '{T}'")[0][0])


# ---- ingest -----------------------------------------------------------------------------------

stop_ingest = threading.Event()
arrival = {}  # key -> when the harness parsed the pushed row
ingest_stats = {"rows": 0, "late": 0, "dups": 0, "updates": 0}


LATE_FRACTION = float(sys.argv[2]) if len(sys.argv) > 2 else 0.01


def post(body):
    req = urllib.request.Request(HTTP + "/write", data=body.encode(), method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def ingest():
    sent, i, rnd = [], 0, random.Random(1)
    while not stop_ingest.is_set():
        buf = []
        for _ in range(int(sys.argv[5]) if len(sys.argv) > 5 else 100):
            r = rnd.random()
            if sent and r < 0.10:
                buf.append(rnd.choice(sent)[0]); ingest_stats["dups"] += 1; continue
            if sent and r < 0.13:
                line, ts, rid = rnd.choice(sent)
                buf.append(f"{T} id={rid}i,px={rnd.random():.6f} {ts}\n"); ingest_stats["updates"] += 1; continue
            ts = time.time_ns()
            if r < 0.13 + LATE_FRACTION:
                ts -= rnd.randint(2, 30) * 1_000_000_000; ingest_stats["late"] += 1
            line = f"{T} id={i}i,px={i % 1000}.5 {ts}\n"
            sent.append((line, ts, i)); sent = sent[-20000:]
            buf.append(line); i += 1
        ingest_stats["rows"] = i
        post("".join(buf))
        time.sleep(0.01)


# ---- the push stream through the production SDK -----------------------------------------------

def subscribe(since):
    db = questdb.connect(f"ws::addr={PUBSUB};")
    try:
        with db.query(f"SUBSCRIBE {T} SINCE {since}") as result:
            for rb in result.iter_arrow():
                tab = pa.Table.from_batches([rb])
                ticks = pc.cast(tab.column("ts"), pa.int64()).to_pylist()
                batch = [{"ts": ts, "id": r["id"], "val": r["px"],
                          "seq": r["qdb_seq_txn"], "op": r["qdb_op"]}
                         for ts, r in zip(ticks, tab.to_pylist())]
                t = time.time_ns() // 1000
                for r in batch:
                    if r["op"] == 0 and len(arrival) < 2_000_000:
                        arrival[(r["ts"], r["id"])] = t
                yield batch
        raise ConnectionError("subscription ended")
    finally:
        db.close()


def main():
    try:
        exec_sql(f"drop table {T}")
    except Exception:
        pass
    exec_sql(f"create table {T} (ts timestamp, id long, px double) timestamp(ts) partition by HOUR WAL "
             f"dedup upsert keys(ts, id)")
    threading.Thread(target=ingest, daemon=True).start()
    time.sleep(5)  # some history first

    visible_at = {}  # key -> wall time it became visible (latency)
    sizes = []

    def now_ticks():
        return time.time_ns() // 1000

    feed = LiveFeed(subscribe, now_ticks, sizes.append, tick_seconds=0.01, log=print, applied_txn=applied_txn)
    w0 = now_ticks() - SETTLE
    oldest = int(sql_rows(f"select cast(min(ts) as long) from {T}")[0][0])

    def histogram():
        db = questdb.connect(f"ws::addr={PUBSUB};")
        try:
            out = db.query(f"HISTOGRAM {T} FROM {oldest} TO {w0} BUCKET 1000000").to_arrow()
            rows = list(zip(*(out.column(c).to_pylist() for c in ("bucket", "n", "seq_txn"))))
        finally:
            db.close()
        f0 = int(rows[-1][2])
        bounds, cum = history_from_buckets(oldest, w0, [(int(b), int(n)) for b, n, _ in rows[:-1]])
        return bounds, cum, f0

    index = start_live(feed, w0, histogram,
                       lambda b, c, f: LiveIndex(Ops, w0, f, b, c, SETTLE, 1, 1_000_000, hot_budget_rows=20_000,
                                                 adaptive=True, min_settle=20_000, max_settle=2_000_000,
                                                 settle_window=60_000_000),
                       lambda fn: threading.Thread(target=fn, daemon=True).start())
    print(f"history {index.size:,} rows, f0={index.f0}")

    # latency: when each pushed live row became readable
    def watch():
        seen = 0
        while not stop_ingest.is_set() or seen < index.size:
            with feed.lock:
                size = index.size
            if size > seen:
                rows = feed.read(seen, size - seen, fetch_range)
                t = time.time_ns() // 1000
                for r in rows or []:
                    if r is not None and r["op"] in (0, 1):
                        visible_at.setdefault((r["ts"], r["id"]), t)
                seen = size
            time.sleep(0.005)
            if stop_ingest.is_set() and time.time() > deadline:
                break

    # stability: re-read random ranges, positions must never change
    positions, violations = {}, []

    def checker():
        rnd = random.Random(2)
        while not stop_ingest.is_set():
            with feed.lock:
                size = index.size
            if size:
                lo = rnd.randrange(size)
                rows = feed.read(lo, min(5000, size - lo), fetch_range) or []
                for k, r in enumerate(rows):
                    key = None if r is None else (r["ts"], r["id"])
                    prev = positions.setdefault(lo + k, key)
                    if prev != key:
                        violations.append((lo + k, prev, key))
            time.sleep(0.2)

    deadline = time.time() + SECONDS + 10
    threading.Thread(target=watch, daemon=True).start()
    threading.Thread(target=checker, daemon=True).start()
    time.sleep(SECONDS)
    stop_ingest.set()
    time.sleep(3)  # let apply + push drain, then fold everything
    with feed.lock:
        index.fold(now_ticks() + 10_000_000)
    view = feed.read(0, index.size, fetch_range)
    feed.stop()

    table = {(int(a), int(b)): float(c) for a, b, c in sql_rows(f"select cast(ts as long), id, px from {T}")}
    keys = [None if r is None else (r["ts"], r["id"]) for r in view]
    last = {}
    for r in view:
        if r is not None:
            last[(r["ts"], r["id"])] = r["val"]
    inserts = [k for k, r in zip(keys, view) if r is not None and r["op"] != OP_UPDATE]
    lat = sorted((t - k[0]) / 1000 for k, t in visible_at.items() if t - k[0] < 1_000_000)
    s = index.stats()
    print(f"ingest: {ingest_stats}")
    print(f"table {len(table):,} rows | view {len(view):,} positions ({s['late_rows']:,} late, "
          f"{len(view) - len(inserts):,} update versions), {s['segments']} segments, hot {s['hot_rows']:,}")
    print(f"checks: every key once={len(inserts) == len(set(inserts)) and set(inserts) == set(table)}, "
          f"last value == table={last == table}, null positions={keys.count(None)}, "
          f"moved positions={len(violations)} of {len(positions):,} re-read, extra={s['extra_rows']}, "
          f"missing={s['missing_rows']}, read retries={feed.read_retries}")
    arr = sorted((arrival[k] - k[0]) / 1000 for k in visible_at if k in arrival and arrival[k] - k[0] < 1_000_000)
    fold = sorted((visible_at[k] - arrival[k]) / 1000 for k in visible_at if k in arrival)
    if arr:
        print(f"  of which push + harness I/O (ts -> parsed): p50 {arr[len(arr) // 2]:.0f} ms, p99 {arr[int(len(arr) * .99)]:.0f} ms")
        print(f"  of which settle + fold (parsed -> readable): p50 {fold[len(fold) // 2]:.0f} ms, p99 {fold[int(len(fold) * .99)]:.0f} ms")
    if lat:
        print(f"row timestamp -> readable: p50 {lat[len(lat) // 2]:.0f} ms, p90 {lat[int(len(lat) * .9)]:.0f} ms, "
              f"p99 {lat[int(len(lat) * .99)]:.0f} ms (settle {SETTLE / 1000:.0f} ms, n={len(lat):,})")
    ok = (len(inserts) == len(set(inserts)) and set(inserts) == set(table) and last == table
          and not violations and keys.count(None) == 0)
    print(f"adapted settle: {s['settle'] / 1000:.0f} ms")
    lg = sorted(l for _, l in index._lags)
    if lg:
        print("lag samples ms: n", len(lg), "p50", lg[len(lg)//2]/1000, "p90", lg[int(len(lg)*.9)]/1000, "p99", lg[int(len(lg)*.99)]/1000, "p99.5", lg[int(len(lg)*.995)]/1000)
    print("RESULT:", "EXACT" if ok else "MISMATCH")
    if violations:
        print("first violations:", violations[:5])
    print("resubscribes", feed.resubscribes)
    for seg in index.segments:
        if seg.kind == "range":
            fetched = Ops.exclude(Ops.ts_range(fetch_range(seg.lo, seg.hi), seg.lo, seg.hi), seg.excl or {})
            if len(fetched) != seg.count:
                hot = None if seg.hot is None else len(seg.hot)
                print(f"SEG lo={seg.lo} hi={seg.hi} count={seg.count} have={len(fetched)} excl={len(seg.excl or {})} hot={hot} pos={seg.pos}")
                if seg.hot is not None:
                    hk = {(r['ts'], r['id']) for r in seg.hot}; fk = {(r['ts'], r['id']) for r in fetched}
                    print('  in hot not table', list(hk - fk)[:3], ' in table not hot', list(fk - hk)[:3])
                    for k in list(hk - fk)[:3]:
                        print('   hot row', [r for r in seg.hot if (r['ts'], r['id']) == k], 'table', sql_rows(f"select cast(ts as long), id, px from {T} where id = {k[1]}"))
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
