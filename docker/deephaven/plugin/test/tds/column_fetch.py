"""Java TDS option column_fetch: cold pages read only the columns asked for. Exactness and speed against the default.

    python column_fetch.py check     # every cell equal to the default mode, with late rows, ties and live inserts
    python column_fetch.py bench     # cold read times on tables shaped like the real ones

Creates and drops throwaway `test_cf_*` tables. Run against a disposable QuestDB + Deephaven (jars of this checkout):

    DH_PORT=39100 QDB_HTTP=http://127.0.0.1:39000 uv run --no-project --with pydeephaven --with pyarrow \
        python column_fetch.py check

bench: ROWS (default 1000000), REPEAT (default 5) and TABLES (default trades,perps_liquidity,orderbooks) scale it.
"""

import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

from pydeephaven import Session

DH_PORT = int(os.environ.get("DH_PORT", "10000"))
# refuse the stack's default (live) ports: see docker/questdb/plugin/test/_qdb.py
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "questdb/plugin/test"))
from _qdb import HTTP as QDB  # noqa: E402
from _qdb import require_disposable  # noqa: E402
from _qdb import sql as q  # noqa: E402

require_disposable(QDB, DH_PORT)
ROWS = int(os.environ.get("ROWS", "1000000"))
REPEAT = int(os.environ.get("REPEAT", "5"))
GOLDEN = Path(__file__).resolve().parents[5] / "docker/ingest/tests/golden/schema.json"
S = Session(host="localhost", port=DH_PORT)
ok_all = True


def ok(cond, what):
    global ok_all
    ok_all &= bool(cond)
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)


def shaped(table):
    """[(name, type, is key)] of a real table, from the ingest's golden schema"""
    return [(c[0], c[1], c[2]) for c in json.loads(GOLDEN.read_text())["columns of " + table]]


def value(name, typ, step_us):
    """SQL expression that fills a column of row x"""
    if name in ("timestamp", "receipt_timestamp", "exchange_timestamp"):
        return f"cast(({{t0}} + x * {step_us}) * 1000 as timestamp_ns)"
    if name == "trade_id":
        return "cast(100000000000 + x as varchar)"
    if typ.startswith("DOUBLE["):
        lv = ",".join(f"100.0 + x % 97 + {k}" for k in range(20))
        return f"ARRAY[[{lv}],[{lv}]]"
    return {
        "SYMBOL": "rnd_symbol('AAA','BBB','CCC','DDD','EEE','FFF')",
        "VARCHAR": "rnd_varchar(8, 12, 0)",
        "STRING": "rnd_str(8, 12, 0)",
        "BOOLEAN": "rnd_boolean()",
        "DOUBLE": "round(rnd_double() * 1000, 3)",
        "LONG": "x",
        "INT": "cast(x % 1000 as int)",
    }.get(typ, "null")


def wait_rows(table, n):
    for _ in range(240):
        if q(f"select count() from {table}")[0][0] == n:
            return
        time.sleep(0.25)
    raise SystemExit(f"{table}: rows not applied")


def create(name, like, rows, step_us, t0):
    cols = shaped(like)
    q(f"drop table if exists {name}")
    keys = ", ".join(c for c, _, k in cols if k)
    q(
        f"create table {name} ({', '.join(f'{c} {t}' for c, t, _ in cols)}) timestamp(timestamp) "
        f"partition by hour wal dedup upsert keys({keys})"
    )
    sel = ", ".join(value(c, t, step_us) + f" {c}" for c, t, _ in cols).replace("{t0}", str(t0))
    q(f"insert into {name} select {sel} from long_sequence({rows})", timeout=300)
    wait_rows(name, rows)
    return [c for c, _, _ in cols]


S.run_script("""
import gc, json, time
import jpy
from deephaven import agg, new_table
from deephaven.column import string_col
from deephaven.liveness_scope import liveness_scope
from qdb_live import tds_table
def cf_open(table, column_fetch, **kw):
    return tds_table(table, history_seconds=None, column_fetch=column_fetch, **kw)
def cf_out(o):
    return new_table([string_col("v", [json.dumps(o)])])
def cf_time(table, column_fetch, op):
    with liveness_scope():             # releases the tables: without it a few runs fill the heap
        t = cf_open(table, column_fetch)   # a new instance per call: nothing of the table is cached in Deephaven
        try:
            t0 = time.perf_counter()
            r = op(t)
            ms = (time.perf_counter() - t0) * 1e3
            st = t.stats()
        finally:
            r = None
            t._j_tds.close()
            t = None
    gc.collect()
    jpy.get_type("java.lang.System").gc()
    rt = jpy.get_type("java.lang.Runtime").getRuntime()
    heap = (rt.totalMemory() - rt.freeMemory()) / 1e6
    return dict(ms=ms, heap=heap, **{k: st[k] for k in ("cold_queries", "cold_cells", "cold_query_ms", "cold_fill_ms", "missing_rows", "unattributed")})
""")


def remote(expr):
    S.run_script(f"cf_o = cf_out({expr})")
    return json.loads(S.open_table("cf_o").to_arrow().column("v")[0].as_py())


def arrow(expr):
    S.run_script(f"cf_a = {expr}")
    return S.open_table("cf_a").to_arrow()


# ---- check -----------------------------------------------------------------------------------------


def same(a, b):
    """equal cells, column by column (nan-safe through the string form of nested values)"""
    return a.num_rows == b.num_rows and all(
        a.column(c).to_pylist() == b.column(c).to_pylist() for c in a.column_names
    )


def by_column(var, names):
    """every column read on its own, so column_fetch pages come from separate queries"""
    return {c: arrow(f"{var}.view(['{c}'])").column(0).to_pylist() for c in names}


def check():
    now_us = int(time.time() * 1e6)
    t0 = now_us - 3600 * 1_000_000
    small = "page_size=4096, hot_rows=1000"

    for like, rows in (("trades", 50_000), ("orderbooks", 20_000), ("perps_liquidity", 20_000)):
        n = f"test_cf_{like}"
        names = create(n, like, rows, 50_000, t0)
        S.run_script(f"cf_w = cf_open('{n}', False, {small})\ncf_n = cf_open('{n}', True, {small})")
        wide = arrow("cf_w")
        cols = by_column("cf_n", names)
        ok(
            wide.num_rows == rows and all(wide.column(c).to_pylist() == v for c, v in cols.items()),
            f"{like}: {rows} rows x {len(names)} columns, read one at a time, equal the default mode",
        )
        S.run_script(f"cf_n2 = cf_open('{n}', True, {small}, pool=4)")
        ok(same(wide, arrow("cf_n2")), f"{like}: all columns read together equal the default mode")
        S.run_script(
            "for t in (cf_w, cf_n, cf_n2): t._j_tds.close()\ncf_w = cf_n = cf_n2 = cf_a = None"
        )

    # equal timestamps, no DEDUP keys: their order needs every column
    n = "test_cf_ties"
    q(f"drop table if exists {n}")
    q(
        f"create table {n} (timestamp timestamp_ns, a long, b symbol, c double) timestamp(timestamp) partition by hour wal"
    )
    q(
        f"insert into {n} select cast(({t0} + x / 7 * 50000) * 1000 as timestamp_ns), rnd_long(0, 9, 0), "
        "rnd_symbol('x','y'), rnd_double() from long_sequence(30000)"
    )
    wait_rows(n, 30_000)
    S.run_script(f"cf_w = cf_open('{n}', False, {small})\ncf_n = cf_open('{n}', True, {small})")
    wide, cols = arrow("cf_w"), by_column("cf_n", ["c", "a", "b", "timestamp"])
    ok(
        all(wide.column(c).to_pylist() == v for c, v in cols.items()),
        "7 rows per timestamp: rows stay together",
    )
    S.run_script("for t in (cf_w, cf_n): t._j_tds.close()\ncf_w = cf_n = cf_a = None")

    # live inserts and late rows (~6/s) while columns are read one by one; each row carries its id in four columns.
    # Not a flood of late rows: at hundreds per second a page read can miss one that is not pushed yet
    # (stats unattributed > 0) and columns or pages read at different moments shift, in BOTH modes.
    n = "test_cf_live"
    q(f"drop table if exists {n}")
    q(
        f"create table {n} (timestamp timestamp_ns, id long, a long, b double, c varchar) timestamp(timestamp) "
        "partition by hour wal dedup upsert keys(timestamp, id)"
    )
    base = 40_000
    row = "id, id a, cast(id as double) b, cast(id as varchar) c"
    q(
        f"insert into {n} select timestamp, {row} from (select cast(({t0} + x * 50000) * 1000 as timestamp_ns) "
        f"timestamp, x id from long_sequence({base}))"
    )
    wait_rows(n, base)
    S.run_script(f"cf_n = cf_open('{n}', True, {small}, safety_net=False)")
    stop, sent = threading.Event(), [0]

    def feed():
        k = 0
        while not stop.is_set():
            k += 1
            us = int(time.time() * 1e6)
            late = t0 + (k * 7919 % base) * 50_000 + 25_000  # between two history rows
            q(
                f"insert into {n} select timestamp, {row} from (select cast(({us} + x) * 1000 as timestamp_ns) timestamp, "
                f"{1_000_000 + k * 100} + x id from long_sequence(20))"
            )
            sent[0] += 20
            if k % 3 == 0:
                q(
                    f"insert into {n} select cast({late} * 1000 as timestamp_ns), {row} "
                    f"from (select {5_000_000 + k} id from long_sequence(1))"
                )
                sent[0] += 1
            time.sleep(0.05)

    th = threading.Thread(target=feed)
    th.start()
    bad = rounds = 0
    end = time.time() + 20
    try:
        while time.time() < end:
            # a new instance each round reads cold pages while late rows land in them
            S.run_script(
                f"cf_l = cf_open('{n}', True, page_size=4096, hot_rows=1000, safety_net=False, max_late_rows={2_000_000 + rounds})\n"
                "time.sleep(0.3)\nfor c in ('id', 'a', 'b', 'c'): cf_l.head(40000).view([c]).select()"
            )
            a = arrow(
                "cf_l.head(40000).where('id != a || id != (long) b || !String.valueOf(id).equals(c)').select()"
            )
            bad += a.num_rows
            rounds += 1
            S.run_script("cf_l._j_tds.close()\ncf_l = cf_a = None")
    finally:
        stop.set()
        th.join()
    time.sleep(2)
    ok(
        bad == 0,
        f"live inserts + late rows: {rounds} rounds of 40000 rows, {bad} rows with columns of different rows",
    )
    ids = arrow("cf_n.view(['id'])").column(0).to_pylist()
    a = arrow("cf_n.view(['a'])").column(0).to_pylist()
    total = q(f"select count() from {n}")[0][0]
    ok(
        ids == a and len(ids) == total == len(set(ids)),
        f"after {sent[0]} live rows: {len(ids)} rows, each once ({total} in QuestDB)",
    )
    st = remote("cf_n.stats()")
    ok(
        st["unattributed"] == 0
        and st["missing_rows"] == 0
        and st["late_rows"] > 0
        and st["failure"] is None,
        f"stats: late {st['late_rows']}, unattributed {st['unattributed']}, missing {st['missing_rows']}, failure {st['failure']}",
    )
    S.run_script("cf_n._j_tds.close()\ncf_n = cf_a = cf_o = None")
    for t in ("trades", "orderbooks", "perps_liquidity", "ties", "live"):
        q(f"drop table if exists test_cf_{t}")


# ---- bench -----------------------------------------------------------------------------------------

BENCH = [
    ("trades", ROWS, [
        ("sum(size)", "t.agg_by([agg.sum_('size')])"),
        ("sum(price * size) by symbol", "t.view(['symbol', 'n = price * size']).agg_by([agg.sum_('n')], by=['symbol'])"),
        ("every column", "t.select()"),
    ]),
    ("perps_liquidity", ROWS // 4, [
        ("avg(mid)", "t.agg_by([agg.avg('mid')])"),
        ("every column", "t.select()"),
    ]),
    ("orderbooks", ROWS // 4, [
        ("count by exchange", "t.count_by('n', by=['exchange'])"),
        ("bids[0][0]", "t.view(['b = bids[0][0]']).agg_by([agg.sum_('b')])"),
        ("bids and asks", "t.view(['m = bids[0][0] + asks[0][0]']).agg_by([agg.sum_('m')])"),
    ]),
]  # fmt: skip


def bench():
    now_us = int(time.time() * 1e6)
    print(f"{'table':<16} {'read':<28} {'mode':<8} {'median ms':>9} {'min':>6} {'max':>6} {'queries':>7} {'Mcells':>7} "
          f"{'query ms':>8} {'of it copy':>10}")  # fmt: skip
    only = os.environ.get("TABLES", "trades,perps_liquidity,orderbooks").split(",")
    for like, rows, reads in [b for b in BENCH if b[0] in only]:
        n = f"test_cf_{like}"
        create(n, like, rows, 10_000, now_us - rows * 10_000 - 60_000_000)
        q(f"select count_distinct(symbol) from {n}")
        for label, op in reads:
            got = {False: [], True: []}
            for i in range(REPEAT + 1):  # the first pair warms up the JIT and the page cache
                for mode in (False, True) if i % 2 else (True, False):
                    r = remote(f"cf_time('{n}', {mode}, lambda t: {op})")
                    if i:
                        got[mode].append(r)
            for mode, name in ((False, "default"), (True, "columns")):
                r, ms = got[mode], [x["ms"] for x in got[mode]]
                med = lambda k: statistics.median(x[k] for x in r)  # noqa: E731, B023
                print(f"{like:<16} {label:<28} {name:<8} {statistics.median(ms):>9.0f} {min(ms):>6.0f} {max(ms):>6.0f} "
                      f"{med('cold_queries'):>7.0f} {med('cold_cells') / 1e6:>7.1f} {med('cold_query_ms'):>8.0f} "
                      f"{med('cold_fill_ms'):>10.0f}", flush=True)  # fmt: skip
        q(f"drop table {n}")


mode = sys.argv[1] if len(sys.argv) > 1 else "check"
if mode == "bench":
    bench()
else:
    check()
    print("PASS" if ok_all else "FAIL")
S.close()
sys.exit(0 if ok_all else 1)
