"""
Functional checks of the qdb.pubsub port against a running QuestDB + plugin (creates and drops ps_*):
SUBSCRIBE with SNAPSHOT ALL / 15m / SINCE, live rows, dedup (exact re-send dropped, a changed value
arrives once as an update), WHERE symbol IN, HISTOGRAM vs SQL, and the events that end a stream
(REPLACE_RANGE from a materialized view refresh, ALTER).

    QDB_HTTP=http://127.0.0.1:19000 QDB_PUBSUB=127.0.0.1:19010 python3 pubsub_checks.py

Never point it at a production server. Requires questdb (the SDK) and pyarrow.
"""

import os
import queue
import sys
import threading
import time

import pyarrow as pa
import questdb
from _qdb import HTTP, PUBSUB, ilp, sql  # noqa: F401

PASS = FAIL = 0


def ok(cond, what):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS  {what}")
    else:
        FAIL += 1
        print(f"FAIL  {what}")


def one(q):
    return sql(q)[0][0]


def wait_applied(table, timeout=20):
    for _ in range(timeout * 10):
        r = sql(f"select writerTxn, sequencerTxn from wal_tables() where name = '{table}'")
        if r and r[0][0] == r[0][1]:
            return
        time.sleep(0.1)
    raise RuntimeError(f"{table} not applied")


class Stream:
    """One subscription read on a thread: rows (dicts) into a queue, then ('END', error text)."""

    def __init__(self, statement):
        self.q = queue.Queue()
        self.rows = []
        self.ended = None
        threading.Thread(target=self._run, args=(statement,), daemon=True).start()

    def _run(self, statement):
        try:
            db = questdb.connect(f"ws::addr={PUBSUB};")
            with db.query(statement) as result:
                for rb in result.iter_arrow():
                    # timestamps as int64 ticks (nanosecond values do not fit datetime)
                    cols = [
                        c.cast(pa.int64()) if pa.types.is_timestamp(c.type) else c
                        for c in rb.columns
                    ]
                    for r in pa.RecordBatch.from_arrays(cols, names=rb.schema.names).to_pylist():
                        self.q.put(r)
            self.q.put(("END", None))
        except Exception as e:  # noqa: BLE001 -- the error text is what is checked
            self.q.put(("END", str(e)))

    def read(self, n=None, quiet=1.0, timeout=20.0):
        """Collect rows until n arrived (or, with n=None, no row for `quiet` s), or the stream ended."""
        deadline, got = time.time() + timeout, []
        while time.time() < deadline and (n is None or len(got) < n):
            try:
                item = self.q.get(timeout=quiet if n is None else 0.2)
            except queue.Empty:
                if n is None:
                    break
                continue
            if isinstance(item, tuple) and item and item[0] == "END":
                self.ended = item[1] or "ended"
                break
            got.append(item)
        self.rows += got
        return got

    def wait_end(self, timeout=20.0):
        self.read(n=10**9, timeout=timeout)
        return self.ended


NOW = time.time_ns()
MIN = 60 * 1_000_000_000
T, MV = "ps_t", "ps_mv"
sql(f"drop materialized view if exists {MV}")
sql(f"drop table if exists {T}")
sql(
    f"create table {T} (ts timestamp, sym symbol, id long, px double) timestamp(ts) partition by hour wal "
    "dedup upsert keys(ts, id)"
)
# 30 old rows (2 h ago) and 90 recent rows (last 5 min)
old = [
    f"{T},sym={'ABC'[i % 3]} id={i}i,px={i}.5 {NOW - 120 * MIN + i * 1_000_000}\n"
    for i in range(30)
]
new = [
    f"{T},sym={'ABC'[i % 3]} id={i}i,px={i}.5 {NOW - 5 * MIN + i * 1_000_000_000}\n"
    for i in range(30, 120)
]
ilp(old + new)
wait_applied(T)
total = one(f"select count() from {T}")
ok(total == 120, f"setup: 120 rows ({total})")

print("--- SNAPSHOT ALL, live rows, dedup")
s = Stream(f"SUBSCRIBE {T} SNAPSHOT ALL")
snap = s.read(n=120)
ok(
    len(snap) == 120 and all(r["qdb_op"] == 3 for r in snap),
    f"SNAPSHOT ALL: 120 rows, qdb_op 3 ({len(snap)})",
)
ok({"qdb_op", "qdb_seq_txn", "ts", "sym", "id", "px"} <= set(snap[0]), f"columns {sorted(snap[0])}")
t_live = time.time_ns()
ilp(
    [
        f"{T},sym=A id=1000i,px=1.0 {t_live}\n",
        f"{T},sym=B id=1001i,px=2.0 {t_live + 1000}\n",
        f"{T},sym=C id=1002i,px=3.0 {t_live + 2000}\n",
    ]
)
live = s.read(n=3)
ok(
    len(live) == 3
    and all(r["qdb_op"] == 0 for r in live)
    and sorted(r["id"] for r in live) == [1000, 1001, 1002],
    f"3 live inserts, qdb_op 0 ({[(r['id'], r['qdb_op']) for r in live]})",
)
ok(all(r["qdb_seq_txn"] and r["qdb_seq_txn"] > 0 for r in live), "live rows carry qdb_seq_txn")
ilp([f"{T},sym=A id=1000i,px=1.0 {t_live}\n"])  # exact re-send
wait_applied(T)
ilp([f"{T},sym=A id=1000i,px=9.0 {t_live}\n"])  # same key, new value
more = s.read(n=1, timeout=10)
extra = s.read(quiet=2.0)
ok(
    len(more) == 1 and more[0]["px"] == 9.0 and more[0]["qdb_op"] == 1 and not extra,
    f"exact re-send dropped, changed value once as update ({[(r['id'], r['px'], r['qdb_op']) for r in more + extra]})",
)

print(
    "--- SNAPSHOT <n>s|m (bounded by the server clock, not the whole table), SINCE, WHERE symbol IN"
)
for spec, secs in (("90s", 90), ("2m", 120)):
    want = one(f"select count() from {T} where ts >= dateadd('s', -{secs}, now())")
    sx = Stream(f"SUBSCRIBE {T} SNAPSHOT {spec}")
    got = sx.read(quiet=2.0)
    ok(
        abs(len(got) - want) <= 2 and len(got) < total,
        f"SNAPSHOT {spec} = SQL count ({len(got)} vs {want}, table {total})",
    )
sql("drop table if exists ps_ns")
sql("create table ps_ns (ts timestamp_ns, sym symbol, id long) timestamp(ts) partition by hour wal")
ilp(
    [f"ps_ns,sym=A id={i}i {NOW - (300 - i * 10) * 1_000_000_000}\n" for i in range(30)]
)  # -300 s .. -10 s
wait_applied("ps_ns")
want = one("select count() from ps_ns where ts >= dateadd('s', -60, now())")
got = Stream("SUBSCRIBE ps_ns SNAPSHOT 60s").read(quiet=2.0)
ok(
    abs(len(got) - want) <= 1 and len(got) < 30,
    f"SNAPSHOT 60s on a TIMESTAMP_NS table = SQL count ({len(got)} vs {want}, table 30)",
)
sql("drop table if exists ps_ns")
want = one(f"select count() from {T} where ts >= dateadd('m', -15, now())")
s2 = Stream(f"SUBSCRIBE {T} SNAPSHOT 15m")
got = s2.read(quiet=2.0)
ok(
    len(got) == want and all(r["qdb_op"] == 3 for r in got),
    f"SNAPSHOT 15m = SQL count ({len(got)} vs {want})",
)
since_ticks = (NOW - 3 * MIN) // 1000
want = one(f"select count() from {T} where ts >= cast({since_ticks} as timestamp)")
s3 = Stream(f"SUBSCRIBE {T} SINCE {since_ticks}")
got = s3.read(quiet=2.0)
ok(len(got) == want, f"SINCE <ticks> = SQL count ({len(got)} vs {want})")
want = one(f"select count() from {T} where sym in ('A','B')")
s4 = Stream(f"SUBSCRIBE {T} SNAPSHOT ALL WHERE sym IN ('A', 'B')")
got = s4.read(quiet=2.0)
ok(
    len(got) == want and {r["sym"] for r in got} == {"A", "B"},
    f"WHERE sym IN snapshot = SQL ({len(got)} vs {want})",
)
t2 = time.time_ns()
ilp(
    [
        f"{T},sym=A id=2000i,px=1.0 {t2}\n",
        f"{T},sym=C id=2001i,px=1.0 {t2 + 1000}\n",
        f"{T},sym=B id=2002i,px=1.0 {t2 + 2000}\n",
    ]
)
got = s4.read(n=2, timeout=10) + s4.read(quiet=2.0)
ok(
    sorted(r["id"] for r in got) == [2000, 2002],
    f"WHERE sym IN live rows filtered ({[r['id'] for r in got]})",
)
got = s2.read(n=4, timeout=10)
ok(
    sorted(r["id"] for r in got if r["id"] >= 2000) == [2000, 2001, 2002],
    "unfiltered stream got all three",
)
s5 = Stream(f"SUBSCRIBE {T} WHERE sym = 'nosuch'")
ok(
    s5.read(quiet=1.5) == [] and s5.ended is None,
    "WHERE sym = <absent value>: no rows, stream stays open",
)
bad = Stream("SELECT 1")
ok(bad.wait_end(10) not in (None, "ended"), f"non-SUBSCRIBE statement rejected ({bad.ended})")

print("--- HISTOGRAM")
wait_applied(T)
lo, hi, w = (NOW - 6 * MIN) // 1000, (NOW + 10 * MIN) // 1000, MIN // 1000
h = Stream(f"HISTOGRAM {T} FROM {lo} TO {hi} BUCKET {w}")
rows = h.read(quiet=2.0)
end = h.wait_end(5)
if rows:
    cols = list(rows[0])
    bucket_col, count_col = "bucket", "n"
    buckets = {r[bucket_col]: r[count_col] for r in rows if r[bucket_col] is not None}
    totals = [r for r in rows if r[bucket_col] is None]
    # bucket starts are epoch-aligned, like SAMPLE BY
    sql_counts = dict(
        sql(
            f"select cast(ts as long) / {w} * {w} b, count() from {T} "
            f"where ts >= cast({lo} as timestamp) and ts < cast({hi} as timestamp) group by b order by b"
        )
    )
    norm = {}
    for k, v in buckets.items():
        kk = k if isinstance(k, int) else int(k.timestamp() * 1_000_000)
        if v:
            norm[kk] = v
    ok(
        norm == {int(k): v for k, v in sql_counts.items()},
        f"HISTOGRAM buckets = SQL ({len(norm)} buckets, {cols})",
    )
    ok(
        len(totals) == 1
        and totals[0][count_col] == sum(sql_counts.values())
        and "seq_txn" in totals[0]
        and totals[0]["seq_txn"] > 0,
        f"HISTOGRAM total row with seq_txn ({totals})",
    )
else:
    ok(False, f"HISTOGRAM returned rows ({end})")
ok(end == "ended", f"HISTOGRAM is finite ({end})")

print("--- HISTOGRAM ... WHERE")


def hist_where(clause):
    st = Stream(f"HISTOGRAM {T} FROM {lo} TO {hi} BUCKET {w} {clause}")
    got = st.read(quiet=2.0)
    return got, st.wait_end(5)


def norm_buckets(rows):
    out = {}
    for r in rows:
        if r["bucket"] is None or not r["n"]:
            continue
        k = r["bucket"]
        out[k if isinstance(k, int) else int(k.timestamp() * 1_000_000)] = r["n"]
    return out


def sql_buckets(pred):
    return {
        int(k): v
        for k, v in sql(
            f"select cast(ts as long) / {w} * {w} b, count() from {T} "
            f"where ts >= cast({lo} as timestamp) and ts < cast({hi} as timestamp) and {pred} "
            f"group by b order by b"
        )
    }


# the test table is quiescent here (wait_applied above), so SQL counts are the reference
for clause, pred in [
    ("WHERE sym IN ('A')", "sym in ('A')"),
    ("WHERE sym = 'A'", "sym in ('A')"),
    ("WHERE sym IN ('A', 'B')", "sym in ('A', 'B')"),
    ("where sym in ('A','nosuch');", "sym in ('A', 'nosuch')"),
]:
    got, end = hist_where(clause)
    tot = [r for r in got if r["bucket"] is None]
    want = sql_buckets(pred)
    ok(norm_buckets(got) == want, f"HISTOGRAM {clause} buckets = SQL ({len(want)} buckets)")
    ok(
        len(tot) == 1 and tot[0]["n"] == sum(want.values()) and tot[0]["seq_txn"] > 0,
        f"HISTOGRAM {clause} total row with seq_txn",
    )
    ok(end == "ended", f"HISTOGRAM {clause} is finite ({end})")
got, end = hist_where("WHERE sym IN ('nosuch')")
tot = [r for r in got if r["bucket"] is None]
ok(
    norm_buckets(got) == {} and len(tot) == 1 and tot[0]["n"] == 0 and tot[0]["seq_txn"] > 0,
    "HISTOGRAM unknown symbol counts 0 (total row keeps seq_txn)",
)
got, end = hist_where("WHERE px IN ('1')")
ok(
    end not in (None, "ended") and not got,
    f"HISTOGRAM WHERE on a non-SYMBOL column rejected ({end})",
)
got, end = hist_where("WHERE nosuchcol IN ('A')")
ok(end not in (None, "ended") and not got, f"HISTOGRAM WHERE on an unknown column rejected ({end})")
got, end = hist_where("WHERE sym IN (A)")
ok(
    end not in (None, "ended") and not got,
    f"HISTOGRAM WHERE with a malformed list rejected ({end})",
)
got, end = hist_where("")
ok(
    norm_buckets(got) == sql_buckets("true") and end == "ended",
    "HISTOGRAM without WHERE unchanged (= SQL)",
)

print("--- HISTOGRAM ... WHERE: large range off the pub/sub thread, cap, column top, partitions")
# QDB_HIST_CAP = the server's pubsub.histogram.max.rows (QDB_PUBSUB_HISTOGRAM_MAX_ROWS) when the
# disposable container sets a small one; unset = the 50,000,000 default (the over-cap check is skipped)
HIST_CAP = int(os.environ.get("QDB_HIST_CAP", "0"))
BASELINE_S = 10.0  # bystander gap measured without a HISTOGRAM first
HT, HT2 = "ps_hist", "ps_hist_top"
for tbl in (HT, HT2):
    sql(f"drop table if exists {tbl}")
sql(f"create table {HT} (ts timestamp, sym symbol, id long) timestamp(ts) partition by hour wal")
# QDB_HIST_ROWS: fewer rows on a small host (same 3.3 h span, so still 4-5 hourly partitions)
N = int(os.environ.get("QDB_HIST_ROWS", "4000000"))
STEP = 12_000_000_000 // N  # 4M rows: one per 3 ms
base = (NOW // 1000 // 3_600_000_000) * 3_600_000_000 - 6 * 3_600_000_000
sql(
    f"insert into {HT} select cast({base} + (x - 1) * {STEP} as timestamp), "
    "rnd_symbol('A', 'B', 'C', 'D'), x from long_sequence(" + str(N) + ")"
)
wait_applied(HT, 120)
hlo, hhi, hw = base, base + N * STEP, 600_000_000
parts = one(f"select count() from table_partitions('{HT}')")
ok(parts >= 3, f"large table spans several partitions ({parts})")


def hist_rows(table, lo_, hi_, w_, clause, timeout=60):
    st = Stream(f"HISTOGRAM {table} FROM {lo_} TO {hi_} BUCKET {w_} {clause}")
    got = st.read(quiet=3.0, timeout=timeout)
    return got, st.wait_end(10)


def sql_hist(table, lo_, hi_, w_, pred):
    return {
        int(k): v
        for k, v in sql(
            f"select cast(ts as long) / {w_} * {w_} b, count() from {table} "
            f"where ts >= cast({lo_} as timestamp) and ts < cast({hi_} as timestamp) and {pred} "
            f"group by b order by b"
        )
    }


# bystander: a live subscriber on the small table T, fed 100 rows/s while the big histogram runs
bys = Stream(f"SUBSCRIBE {T}")
bys.read(n=1, timeout=3, quiet=0.3)
arrivals, stop_feed = [], threading.Event()


def feed():
    i = 9_000_000
    while not stop_feed.is_set():
        ilp([f"{T},sym=Z id={i}i {time.time_ns()}\n"])
        i += 1
        time.sleep(0.01)


def collect():
    while not stop_feed.is_set():
        try:
            item = bys.q.get(timeout=0.05)
        except queue.Empty:
            continue
        if isinstance(item, dict):
            arrivals.append(time.time())


threading.Thread(target=feed, daemon=True).start()
threading.Thread(target=collect, daemon=True).start()
time.sleep(1.0)
# baseline: the same subscriber and feed without a HISTOGRAM, so a CPU-capped or busy server (whose
# scheduler alone makes gaps) is judged by what the HISTOGRAM adds, not by an absolute number
b_start = time.time()
time.sleep(BASELINE_S)
b_arr = [a for a in arrivals if b_start <= a <= time.time()]
b_gap = max((b - a for a, b in zip(b_arr, b_arr[1:])), default=9.9)
span_hi = hhi if not HIST_CAP else hlo + (HIST_CAP // 2) * STEP  # under the cap when one is set
t_start = time.time()
got, end = hist_rows(HT, hlo, span_hi, hw, "WHERE sym IN ('A', 'C')")
t_end = time.time()
stop_feed.set()
time.sleep(0.2)
want = sql_hist(HT, hlo, span_hi, hw, "sym in ('A', 'C')")
tot = [r for r in got if r["bucket"] is None]
ok(
    norm_buckets(got) == want and len(tot) == 1 and tot[0]["n"] == sum(want.values()),
    f"large filtered HISTOGRAM = SQL ({len(want)} buckets, {sum(want.values())} rows, {t_end - t_start:.2f} s)",
)
ok(end == "ended", f"large filtered HISTOGRAM is finite ({end})")
inside = [a for a in arrivals if t_start <= a <= t_end]
gaps = [b - a for a, b in zip(inside, inside[1:])]
mx = max(gaps) if gaps else 9.9
ok(
    len(inside) >= 5 and len(b_arr) >= 5 and mx <= b_gap + 0.050,
    f"bystander subscriber max gap {mx * 1000:.0f} ms during the query ({len(inside)} rows) <= "
    f"baseline {b_gap * 1000:.0f} ms without it ({len(b_arr)} rows, {BASELINE_S:.0f} s) + 50 ms",
)
bys_end = bys.ended
ok(bys_end is None, f"bystander still subscribed ({bys_end})")

if HIST_CAP:
    got, end = hist_rows(HT, hlo, hhi, hw, "WHERE sym IN ('A')")
    ok(
        not got and end not in (None, "ended") and "pubsub.histogram.max.rows" in end,
        f"filtered HISTOGRAM over the row cap rejected, error names the cap ({end})",
    )
    # the unfiltered query is not capped (it never reads rows)
    got, end = hist_rows(HT, hlo, hhi, hw, "")
    ok(
        sum(r["n"] for r in got if r["bucket"] is None) == N and end == "ended",
        "unfiltered HISTOGRAM unaffected by the cap",
    )
else:
    print("SKIP  over-cap check (set QDB_HIST_CAP to the server's pubsub.histogram.max.rows)")

# bucket cap (pubsub.histogram.max.buckets, default 1,000,000; QDB_HIST_BUCKET_CAP names the server's):
# a tiny BUCKET over rows that all fall in different buckets must be refused, not built and sent
BUCKET_CAP = int(os.environ.get("QDB_HIST_BUCKET_CAP", "1000000"))
if N > BUCKET_CAP:
    clauses = ["", "WHERE sym IN ('A', 'B', 'C', 'D')"]
    if 0 < HIST_CAP <= BUCKET_CAP:
        print("SKIP  bucket cap with WHERE (this server's row cap is reached first)")
        clauses.pop()
    for clause in clauses:
        got, end = hist_rows(HT, hlo, hhi, 1000, clause)  # 1000 ticks (1 us) < the 3 ms row spacing
        ok(
            not got and end not in (None, "ended") and "pubsub.histogram.max.buckets" in end,
            f"HISTOGRAM {'WHERE ' if clause else 'unfiltered '}with more buckets than the cap rejected ({end})",
        )
    got, end = hist_rows(HT, hlo, hhi, hw, "")
    ok(end == "ended" and len(got) > 1, "HISTOGRAM with a sane BUCKET still answers")
else:
    print("SKIP  bucket-cap check (needs more rows than QDB_HIST_BUCKET_CAP)")

# column added mid-partition (column top), then a symbol value that appears only after earlier data
sql(f"create table {HT2} (ts timestamp, a symbol, id long) timestamp(ts) partition by hour wal")
b2 = (NOW // 1000 // 3_600_000_000) * 3_600_000_000 - 3 * 3_600_000_000
sql(
    f"insert into {HT2} select cast({b2} + (x - 1) * 1000000 as timestamp), rnd_symbol('A', 'B'), x "
    "from long_sequence(5000)"
)
wait_applied(HT2)
sql(f"alter table {HT2} add column b symbol")
sql(
    f"insert into {HT2} select cast({b2} + 5000 * 1000000 + (x - 1) * 1000000 as timestamp), 'A', "
    "5000 + x, rnd_symbol('X', 'Y') from long_sequence(5000)"
)
wait_applied(HT2)
t2lo, t2hi, t2w = b2, b2 + 10_000 * 1_000_000, 900_000_000
for col, vals in [("b", "('X')"), ("b", "('X', 'Y')"), ("a", "('A')")]:
    got, end = hist_rows(HT2, t2lo, t2hi, t2w, f"WHERE {col} IN {vals}")
    want = sql_hist(HT2, t2lo, t2hi, t2w, f"{col} in {vals}")
    ok(
        norm_buckets(got) == want and end == "ended",
        f"column top: HISTOGRAM WHERE {col} IN {vals} = SQL ({sum(want.values())} rows)",
    )
# a symbol value added after the first query is found by the next one
got, end = hist_rows(HT2, t2lo, t2hi, t2w, "WHERE b IN ('LATE')")
ok(norm_buckets(got) == {} and end == "ended", "unknown symbol counts 0 before it exists")
sql(f"insert into {HT2} values (cast({b2} + 9999 * 1000000 as timestamp), 'A', 99999, 'LATE')")
wait_applied(HT2)
got, end = hist_rows(HT2, t2lo, t2hi, t2w, "WHERE b IN ('LATE')")
ok(
    sum(norm_buckets(got).values()) == 1 and end == "ended",
    "a symbol added after the data is counted by the next query",
)
for tbl in (HT, HT2):
    sql(f"drop table if exists {tbl}")

print("--- events that end a stream")
sql(
    f"create materialized view {MV} as (select ts, sym, count() c, sum(px) s from {T} sample by 1m) partition by hour"
)
for _ in range(100):
    if one(f"select count() from {MV}") > 0:
        break
    time.sleep(0.2)
time.sleep(1)
sm = Stream(f"SUBSCRIBE {MV}")
time.sleep(1.5)
ilp(
    [f"{T},sym=A id=3000i,px=1.0 {time.time_ns()}\n"]
)  # the refresh rewrites the open bucket: REPLACE_RANGE
end = sm.wait_end(30)
# the refresh commits REPLACE_RANGE data, possibly after a refresh-state (non-data) transaction:
# either ends the stream
ok(
    end is not None and ("REPLACE_RANGE" in end or "materialized view" in end or "non-data" in end),
    f"mat view refresh (REPLACE_RANGE) ends the stream ({end})",
)
sa = Stream(f"SUBSCRIBE {T}")
time.sleep(1.5)
sql(f"alter table {T} add column extra int")
ilp([f"{T},sym=A id=3001i,px=1.0 {time.time_ns()}\n"])
end = sa.wait_end(20)
ok(
    end is not None and ("schema" in end.lower() or "ALTER" in end),
    f"ALTER ends the stream ({end})",
)

print("--- PROGRESS marker (qdb_op = 4)")
PT = "ps_progress"
sql(f"drop table if exists {PT}")
sql(f"create table {PT} (ts timestamp, sym symbol, id long) timestamp(ts) partition by hour wal")
ilp([f"{PT},sym=A id=1i {time.time_ns()}\n"])
wait_applied(PT)
OP, TX = "qdb_op", "qdb_seq_txn"
# opt-in: a plain subscription never sees a marker, not even when idle
plain = Stream(f"SUBSCRIBE {PT}")
# idle heartbeat: a quiet table still yields markers (PROGRESS 200 = 200 ms idle interval)
hb = Stream(f"SUBSCRIBE {PT} PROGRESS 200")
rows = hb.read(n=3, timeout=5)
ok(len(rows) >= 3 and all(r[OP] == 4 for r in rows), f"idle table: heartbeat markers ({len(rows)})")
ok(
    all(r["id"] is None and r["sym"] is None and r["ts"] is None for r in rows),
    "marker rows carry NULL data columns",
)
applied = one(f"select writerTxn from wal_tables() where name = '{PT}'")
ok(
    rows and rows[-1][TX] >= applied,
    f"marker txn {rows[-1][TX] if rows else None} >= applied {applied}",
)
# filtered out: transactions for a symbol the subscriber does not follow move the marker, no data rows
flt = Stream(
    f"SUBSCRIBE {PT} WHERE sym IN ('A') PROGRESS 5000"
)  # long idle: only txn movement can emit
time.sleep(0.5)
flt.read(quiet=0.3)
before = max([r[TX] for r in flt.rows] or [0])
ilp([f"{PT},sym=B id={100 + i}i {time.time_ns()}\n" for i in range(5)])
wait_applied(PT)
applied = one(f"select writerTxn from wal_tables() where name = '{PT}'")
got = flt.read(quiet=1.0)
ok(got and all(r[OP] == 4 for r in got), f"filtered-out txn: marker only, no data row ({len(got)})")
ok(got and max(r[TX] for r in got) >= applied > before, f"marker reaches applied txn {applied}")
# never ahead of rows: every data row of txn T arrives before a marker with txn >= T
mixed = Stream(f"SUBSCRIBE {PT} PROGRESS 100")
time.sleep(0.5)
for i in range(20):
    ilp([f"{PT},sym=A id={1000 + i}i {time.time_ns()}\n"])
    time.sleep(0.02)
wait_applied(PT)
time.sleep(1.5)
mixed.read(quiet=0.5)
seen_max_marker, bad = 0, 0
for r in mixed.rows:
    if r[OP] == 4:
        seen_max_marker = max(seen_max_marker, r[TX])
    elif r[TX] <= seen_max_marker:
        bad += 1  # a data row behind a marker that already claimed its txn
ok(
    sum(1 for r in mixed.rows if r[OP] != 4 and r["id"] >= 1000) == 20,
    "all 20 rows delivered with markers on",
)
ok(bad == 0, f"no data row arrives after a marker that covers it ({bad})")
ok(
    not any(r[OP] == 4 for r in plain.rows + plain.read(quiet=0.5)),
    "plain subscription: no markers",
)
# rate limit: a txn burst does not produce one marker per txn
burst = Stream(f"SUBSCRIBE {PT} WHERE sym IN ('Z') PROGRESS 60000")
time.sleep(0.5)
burst.read(quiet=0.3)
n0 = len(burst.rows)
t_burst = time.time()
for i in range(60):
    ilp([f"{PT},sym=B id={5000 + i}i {time.time_ns()}\n"])
    time.sleep(0.01)
wait_applied(PT)
t_burst = time.time() - t_burst
time.sleep(1.0)
burst.read(quiet=0.5)
nm = len(burst.rows) - n0
# at most one marker per pubsub.progress.min.millis (100) while the txns pass, whatever the burst took
cap = int(t_burst / 0.1) + 3
ok(
    0 < nm <= min(cap, 30),
    f"60 filtered txns in {t_burst:.2f} s -> {nm} markers, rate limited (<= {cap})",
)
# SNAPSHOT + PROGRESS and SINCE + PROGRESS parse and start with the snapshot rows, then markers
snap = Stream(f"SUBSCRIBE {PT} SNAPSHOT ALL PROGRESS 200")
rows = snap.read(quiet=1.0, timeout=3)  # every snapshot row, then heartbeat markers (200 ms idle)
ops = [r[OP] for r in rows]
ok(
    3 in ops and 4 in ops and max(i for i, o in enumerate(ops) if o == 3) < ops.index(4),
    f"SNAPSHOT + PROGRESS: snapshot rows ({ops.count(3)}) first, then markers ({ops.count(4)})",
)
bad_opt = Stream(f"SUBSCRIBE {PT} PROGRESS 5")
ok(bad_opt.wait_end(5) is not None, "PROGRESS 5 (< 10 ms) is rejected")
sql(f"drop table if exists {PT}")

sql(f"drop materialized view if exists {MV}")
sql(f"drop table if exists {T}")
print(f"passed={PASS} failed={FAIL}", flush=True)
# not sys.exit: the SDK threads of open streams can abort the interpreter while it shuts down (exit 134)
os._exit(1 if FAIL else 0)
