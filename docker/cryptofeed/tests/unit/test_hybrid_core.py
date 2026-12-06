"""
Live table logic: positions never move, every row appears exactly once, late rows are kept,
the live tail is served from RAM within a budget, re-reads from QuestDB reproduce the same
positions. No server: a fake WAL table, a fake push stream and a simulated clock.

Runs under pytest, or directly: python3 test_hybrid_core.py
"""

import random
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "data/deephaven/notebooks/lib"))

from qdb_hybrid_core import (  # noqa: E402
    OP_HISTORY,
    OP_INSERT,
    OP_SNAPSHOT,
    OP_UPDATE,
    LiveFeed,
    LiveIndex,
    freeze_history,
    history_from_buckets,
    start_live,
)

# ---- list-backed row storage (the glue uses Arrow) -------------------------------------


class ListOps:
    num_rows = staticmethod(len)
    concat = staticmethod(lambda parts: [r for p in parts for r in p])
    slice = staticmethod(lambda rows, lo, n: rows[lo : lo + n])

    @staticmethod
    def split_ts(rows, w):
        return [r for r in rows if r["ts"] < w], [r for r in rows if r["ts"] >= w]

    @staticmethod
    def drop_counted(rows, w0, f0):
        return [r for r in rows if not (r["ts"] < w0 and r["seq"] <= f0)]

    @staticmethod
    def new_keys(rows):
        return [(r["id"], r["ts"]) for r in rows if r["op"] in (OP_INSERT, OP_SNAPSHOT)]

    @staticmethod
    def collapse(rows):
        first, last = {}, {}
        for r in rows:
            first.setdefault(r["id"], r["op"])
            last[r["id"]] = r
        return [dict(r, op=first[k]) for k, r in last.items()]

    sort = staticmethod(lambda rows: sorted(rows, key=lambda r: (r["ts"], r["id"])))

    @staticmethod
    def exclude(rows, excl):
        left = dict(excl)
        out = []
        for r in rows:
            if left.get(r["id"], 0) > 0:
                left[r["id"]] -= 1
            else:
                out.append(r)
        return out

    ts_range = staticmethod(lambda rows, lo, hi: [r for r in rows if lo <= r["ts"] < hi])

    @staticmethod
    def fit(rows, n):
        extra = max(0, len(rows) - n)
        missing = max(0, n - len(rows))
        return rows[:n] + [None] * missing, extra, missing

    as_history = staticmethod(lambda rows: rows)
    max_seq = staticmethod(
        lambda rows: max((r["seq"] for r in rows if r.get("seq") is not None), default=None)
    )
    live_ts = staticmethod(lambda rows, k: [r["ts"] for r in rows if r["op"] == OP_INSERT][:k])


class FakeTable:
    """QuestDB with DEDUP on id: rows {ts, id, val}; transactions; applied == committed."""

    def __init__(self):
        self.rows = {}  # id -> {ts, id, val}
        self.txn = 0
        self.queries = 0
        self.mu = threading.RLock()

    def commit(self, rows):
        with self.mu:
            return self._commit(rows)

    def _commit(self, rows):
        """rows: [(ts, id, val)] -> pushed batch (as the plugin would send it)."""
        self.txn += 1
        out = []
        for ts, rid, val in rows:
            prev = self.rows.get(rid)
            if prev is not None and prev["val"] == val and prev["ts"] == ts:
                continue  # identical re-send: QuestDB keeps the row, the plugin drops it
            op = OP_UPDATE if prev is not None else OP_INSERT
            self.rows[rid] = {"ts": ts, "id": rid, "val": val}
            out.append({"ts": ts, "id": rid, "val": val, "seq": self.txn, "op": op})
        return out

    def snapshot(self, since):
        return [
            dict(r, seq=self.txn, op=OP_SNAPSHOT)
            for r in ListOps.sort(self.rows.values())
            if r["ts"] >= since
        ]

    def fetch_range(self, lo, hi):
        with self.mu:
            return self._fetch(lo, hi)

    def _fetch(self, lo, hi):
        self.queries += 1
        return [
            dict(r, seq=None, op=OP_HISTORY)
            for r in ListOps.sort(self.rows.values())
            if lo <= r["ts"] < hi
        ]

    def history(self, w0):
        """(bounds, cum) like qdb_prefix: 10-tick buckets below w0."""
        bounds, cum = [0], [0]
        for b in range(10, w0 + 10, 10):
            hi = min(b, w0)
            cum.append(cum[-1] + sum(1 for r in self.rows.values() if bounds[-1] <= r["ts"] < hi))
            bounds.append(hi)
            if hi == w0:
                break
        return bounds, cum


def new_index(table, w0, f0, settle=5, hot_budget=10**9, history=True):
    bounds, cum = table.history(w0) if history else ([w0], [0])
    return LiveIndex(
        ListOps,
        w0,
        f0,
        bounds,
        cum,
        settle_ticks=settle,
        align_ticks=1,
        segment_ticks=20,
        hot_budget_rows=hot_budget,
    )


def view(index, table):
    return index.read(0, index.size, table.fetch_range) or []


def ids(rows):
    return [None if r is None else r["id"] for r in rows]


# ---- tests ---------------------------------------------------------------------------


def test_history_then_push_every_row_once():
    t = FakeTable()
    t.commit([(i, f"h{i}", 0) for i in range(0, 100, 3)])
    w0 = 100
    idx = new_index(t, w0, f0=t.txn)
    idx.push(t.snapshot(w0), now_ticks=100)
    for now in range(101, 200):
        idx.push(t.commit([(now - 2, f"r{now}", 0)]), now_ticks=now)
    idx.fold(300)
    v = ids(view(idx, t))
    assert sorted(v) == sorted(t.rows) and len(v) == len(set(v))


def test_late_rows_kept_and_never_displace():
    t = FakeTable()
    t.commit([(i, f"h{i}", 0) for i in range(50)])
    idx = new_index(t, 50, f0=t.txn, settle=3)
    idx.push(t.snapshot(50), 50)
    for now in range(51, 120):
        idx.push(t.commit([(now - 1, f"r{now}", 0)]), now)
    idx.fold(200)  # everything pending is published
    before = ids(view(idx, t))
    # late inserts into history and into already-folded live ranges
    for k, ts in enumerate([5, 17, 60, 88, 90, 90]):
        idx.push(t.commit([(ts, f"late{k}", 0)]), 200)
    after = ids(view(idx, t))
    assert after[: len(before)] == before  # nothing moved
    assert after[len(before) :] == [f"late{k}" for k in range(6)]  # appended, visible at once
    assert sorted(after) == sorted(t.rows) and len(after) == len(set(after))
    assert idx.late_rows == 6 and idx.extra_rows == 0 and idx.missing_rows == 0


def test_cold_reread_matches_hot_positions():
    t = FakeTable()
    idx = new_index(t, 0, f0=0, settle=2, history=False)
    rnd = random.Random(7)
    for now in range(1, 400):
        rows = [(now - rnd.randint(0, 4), f"x{now}_{j}", 0) for j in range(rnd.randint(0, 5))]
        idx.push(t.commit(rows), now)
    idx.fold(1000)
    hot = ids(view(idx, t))
    q0 = t.queries
    idx.hot_budget = 0
    idx._evict()
    cold = ids(view(idx, t))
    assert cold == hot, "a re-read from QuestDB must reproduce every position"
    assert t.queries > q0
    assert sorted(cold) == sorted(t.rows) and len(cold) == len(set(cold))


def test_hot_tail_served_without_queries_and_bounded():
    t = FakeTable()
    idx = new_index(t, 0, f0=0, settle=1, hot_budget=50, history=False)
    for now in range(1, 300):
        idx.push(t.commit([(now - 1, f"r{now}", 0)]), now)
    assert idx.hot_rows <= 50 + 20  # budget, plus the segment still growing
    q0 = t.queries
    tail = idx.read(idx.size - 10, 10, t.fetch_range)
    assert len(tail) == 10 and t.queries == q0  # live tail: RAM, no SQL


def test_updates_are_appended_as_a_change_log():
    t = FakeTable()
    idx = new_index(t, 0, f0=0, settle=1, history=False)
    idx.push(t.commit([(1, "a", 10), (2, "b", 20)]), 5)  # folded
    idx.push(t.commit([(1, "a", 11)]), 6)  # update of a folded key -> appended
    idx.push(t.commit([(1, "a", 11)]), 7)  # identical re-send -> nothing (plugin drops it)
    v = view(idx, t)
    assert ids(v) == ["a", "b", "a"]
    last = {}
    for r in v:
        last[r["id"]] = r["val"]
    assert last == {"a": 11, "b": 20}  # last_by(keys) == table
    assert idx.extra_rows == 0 and idx.missing_rows == 0


def test_rows_counted_in_history_are_not_pushed_twice():
    t = FakeTable()
    t.commit([(i, f"h{i}", 0) for i in range(20)])
    s = t.txn  # subscription snapshot point
    pushed_before_freeze = t.commit([(7, "late-before-freeze", 0), (25, "new", 0)])
    f0 = t.txn  # history counted here (includes late-before-freeze)
    idx = new_index(t, 20, f0=f0, settle=1)
    idx.push([r for r in t.snapshot(20) if r["seq"] <= s or True], 21)
    idx.push(pushed_before_freeze, 21)  # buffered batch replayed after the freeze
    idx.push(t.commit([(8, "late-after-freeze", 0)]), 40)
    v = ids(view(idx, t))
    assert v.count("late-before-freeze") == 1 and v.count("late-after-freeze") == 1
    assert sorted(set(v)) == sorted(t.rows)


def test_history_from_buckets():
    b, c = history_from_buckets(105, 200, [(100, 3), (120, 2), (190, 1)])
    assert b == [105, 120, 190, 200] and c == [0, 3, 5, 6]  # each bucket runs to the next one
    assert history_from_buckets(5, 50, []) == ([5, 50], [0, 0])


def test_freeze_retries_until_still():
    txns = iter([5, 6, 6, 6])
    calls = []
    bounds, cum, f = freeze_history(
        lambda: next(txns), lambda: (calls.append(1), ([0], [0]))[1], pause=lambda: None
    )
    assert f == 6 and len(calls) == 2


def test_live_feed_threads_end_to_end():
    """Real threads: stream + ticker + concurrent readers; positions monotone and stable."""
    t = FakeTable()
    t.commit([(i, f"h{i}", 0) for i in range(100)])
    clock = [100]
    lock = threading.Lock()
    pushes = []
    cond = threading.Condition()

    def subscribe(since):
        with lock:
            pushes.append(t.snapshot(since))
        cursor = 0
        while True:
            with cond:
                cond.wait_for(lambda: len(pushes) > cursor or feed.stopped.is_set(), timeout=1)
            if feed.stopped.is_set():
                return
            while cursor < len(pushes):
                yield pushes[cursor]
                cursor += 1

    sizes = []
    feed = LiveFeed(
        subscribe,
        lambda: clock[0],
        sizes.append,
        tick_seconds=0.001,
        log=lambda *_: None,
        applied_txn=lambda: t.txn,
    )
    start_live(
        feed,
        100,
        lambda: (*t.history(100), t.txn),
        lambda b, c, f: LiveIndex(ListOps, 100, f, b, c, 3, 1, 20, 10**9),
        lambda fn: threading.Thread(target=fn, daemon=True).start(),
        timeout=5,
    )
    seen = []
    for now in range(101, 400):
        with lock:
            batch = t.commit(
                [(now - 1, f"r{now}", 0)] + ([(now - 30, f"late{now}", 0)] if now % 17 == 0 else [])
            )
        with cond:
            pushes.append(batch)
            cond.notify_all()
        clock[0] = now
        if now % 25 == 0:
            seen.append(ids(feed.read(0, 10**9, t.fetch_range) or []))
    time.sleep(0.2)
    clock[0] = 500
    time.sleep(0.2)
    feed.stop()
    with cond:
        cond.notify_all()
    final = ids(feed.read(0, 10**9, t.fetch_range))
    for snap in seen:
        assert final[: len(snap)] == snap  # never moved
    assert sizes == sorted(sizes)
    assert sorted(final) == sorted(t.rows) and len(final) == len(set(final))


def test_adaptive_settle_follows_arrival_lag():
    t = FakeTable()
    idx = LiveIndex(
        ListOps,
        0,
        0,
        [0],
        [0],
        settle_ticks=5,
        align_ticks=1,
        segment_ticks=20,
        hot_budget_rows=10**9,
        adaptive=True,
        min_settle=5,
        max_settle=500,
    )
    for now in range(100, 3000):
        idx.push(t.commit([(now - 40, f"r{now}", 0)]), now)  # every row arrives 40 ticks late
    assert 40 <= idx.settle <= 60  # adapted: rows now fold in place instead of going LATE
    late_before = idx.late_rows
    for now in range(3000, 3500):
        idx.push(t.commit([(now - 40, f"s{now}", 0)]), now)
    assert idx.late_rows == late_before
    idx.push(t.commit([(10, "outlier", 0)]), 3500)  # one far outlier: kept as LATE, settle stays
    assert idx.late_rows == late_before + 1 and idx.settle <= 60


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                import traceback

                traceback.print_exc()
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)


def test_hashable_nested_lists():
    from qdb_hybrid_core import hashable

    assert hashable([[1.0, 2.0], [3.0]]) == ((1.0, 2.0), (3.0,))
    assert hashable(5) == 5
    hash(hashable([[1], [2, [3]]]))
