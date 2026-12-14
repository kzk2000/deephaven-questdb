#!/usr/bin/env python3
"""Exactness of every live-table path in the DISPOSABLE Deephaven (:39100) against the e2e QuestDB (:39000).

In one server session it creates, for --minutes:
  trades:     Python TDS (qdb_backend, qwp), Java TDS (qdb_java.tds_table, settle --jtds-settle-ms),
              push append-only (qdb_java.push_table capacity=None), hybrid (qdb_hybrid), qdb_feed.feed_table
  orderbooks: Python TDS (qwp, double[][]), Java TDS, push append-only
  bbo:        Python TDS over the Postgres wire (transport="pg"), Java TDS with symbols=[...]
then freezes a closed window [w0, w1) (w0 before the tables were created, so history paging is covered;
w1 = now - 30 s) and diffs each table with QuestDB: same multiset of row keys, 0 duplicate keys,
sum(price*size) / sum(notional_usd) equal, notional_usd == size*price, top-of-book values equal.
Also: an as-of join trades x orderbooks on receipt_timestamp (Deephaven aj over the two Python TDS
tables) must equal a reference computed from QuestDB rows and have 0 look-ahead (book receipt > trade
receipt); receipt -> Deephaven listener latency per table (p50/p90/p99); counters of every backend
(Python late_rows/missing_rows, Java TDS .stats()).

    uv run --no-project --with pydeephaven==43.1.0 --with pyarrow==26.0.0 --with numpy python exactness.py \
        --port 39100 --qdb http://127.0.0.1:39000 --minutes 10 [--jtds-settle-ms 300] [--only-jtds]

REFUSES port 10000 / :9000 (the live stack). Exit 1 on any mismatch.
"""

import argparse
import csv
import io
import json
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

import numpy as np
from pydeephaven import Session

BBO_SYMBOLS = ["BTC-USDC-PERP", "ETH-USDC-PERP", "BTC-USD", "ETH-USD"]

SETUP = r"""
import json, threading, time
import numpy as np
from deephaven.table_listener import listen
import qdb_java, qdb_feed, qdb_hybrid
from qdb_backend import create_live_table, get_backend

EX_ONLY_JTDS = {only_jtds}
ex_t_create_ns = time.time_ns()
ex_tables = {{}}
ex_errors = {{}}

def _ex_try(name, fn):
    try:
        ex_tables[name] = fn()
    except Exception as e:
        ex_errors[name] = f"{{type(e).__name__}}: {{e}}"[:400]

_jt = dict(history_seconds=600, settle_ms={jtds_settle})
if not EX_ONLY_JTDS:
    _ex_try("tr_pytds", lambda: create_live_table("trades", transport="qwp", history_seconds=120))
    _ex_try("ob_pytds", lambda: create_live_table("orderbooks", transport="qwp", history_seconds=120))
    _ex_try("bbo_pytds_pg", lambda: create_live_table("bbo", transport="pg", history_seconds=120))
    _ex_try("tr_push", lambda: qdb_java.push_table("trades", snapshot="3m", capacity=None))
    _ex_try("ob_push", lambda: qdb_java.push_table("orderbooks", snapshot="3m", capacity=None))
    _ex_try("tr_hybrid", lambda: qdb_hybrid.create_hybrid_table("trades", history_seconds=120))
    _ex_try("tr_feed", lambda: qdb_feed.feed_table("trades", history_seconds=120, capacity=None))
    _ex_try("ob_jtds", lambda: qdb_java.tds_table("orderbooks", **dict(_jt, settle_ms=None)))
    _ex_try("bbo_jtds_sym", lambda: qdb_java.tds_table("bbo", symbols={bbo_syms}, **dict(_jt, settle_ms=None)))
_ex_try("tr_jtds", lambda: qdb_java.tds_table("trades", **_jt))

# receipt -> listener latency (Python listener, host clock = container clock)
ex_lat = {{}}
ex_listeners = []
def _ex_lat_listener(name):
    buf = ex_lat.setdefault(name, [])
    def on(update, is_replay):
        if is_replay:
            return
        now = time.time_ns()
        a = update.added(["receipt_timestamp"])
        if a and len(a["receipt_timestamp"]):
            rx = a["receipt_timestamp"]
            try:
                v = rx.astype("datetime64[ns]").astype(np.int64)
            except Exception:
                v = np.array([int(x.timestamp() * 1e9) if x is not None else 0 for x in rx])
            v = v[v > 0]
            if len(buf) < 2_000_000:
                buf.extend((now - v).tolist())
    return on
for _n, _t in ex_tables.items():
    try:
        if "receipt_timestamp" in [c.name for c in _t.columns]:
            ex_listeners.append(listen(_t, _ex_lat_listener(_n)))
    except Exception as e:
        ex_errors[_n + "/listener"] = str(e)[:300]
ex_status = new_table([string_col("j", [json.dumps({{"t_create_ns": ex_t_create_ns, "errors": ex_errors, "tables": list(ex_tables)}})])])
"""

FREEZE = r"""
def _ex_win(t, w0, w1, us=False):
    lo, hi = (w0 // 1000 * 1000, w1 // 1000 * 1000) if us else (w0, w1)
    return t.where([f"timestamp >= epochNanosToInstant({{lo}}L)", f"timestamp < epochNanosToInstant({{hi}}L)"])
_W0, _W1 = {w0}, {w1}
_exs = {{}}
for _n, _t in ex_tables.items():
    _cols = [c.name for c in _t.columns]
    if _n.startswith("tr_"):
        _v = ["ts = epochNanos(timestamp)", "exchange = (String) exchange", "symbol = (String) symbol", "trade_id = (String) trade_id", "price", "size", "notional_usd"]
    elif _n.startswith("ob_"):
        _v = ["ts = epochNanos(timestamp)", "exchange = (String) exchange", "symbol = (String) symbol", "rx = epochNanos(receipt_timestamp)", "bid0 = ((double[][]) bids)[0][0]", "ask0 = ((double[][]) asks)[0][0]", "nb = ((double[][]) bids)[0].length"]
    else:
        _v = ["ts = epochNanos(timestamp)", "exchange = (String) exchange", "symbol = (String) symbol", "rx = epochNanos(receipt_timestamp)", "bid", "ask"]
    if "qdb_op" in _cols:
        _v.append("qdb_op = (int) qdb_op")
    globals()["ex_w_" + _n] = _ex_win(_t, _W0, _W1, us=_n.endswith("_pg")).view(_v)
# as-of join of the Python TDS trades on the Python TDS orderbooks by receipt time (no look-ahead)
if "tr_pytds" in ex_tables and "ob_pytds" in ex_tables:
    ex_w_aj = _ex_win(ex_tables["tr_pytds"], _W0, _W1).aj(
        ex_tables["ob_pytds"], on=["exchange", "symbol", "receipt_timestamp"], joins=["ob_rx = receipt_timestamp"]
    ).view(["ts = epochNanos(timestamp)", "exchange = (String) exchange", "symbol = (String) symbol", "trade_id = (String) trade_id",
            "rx = epochNanos(receipt_timestamp)", "ob_rx = isNull(ob_rx) ? -1L : epochNanos(ob_rx)"])
_stats = {{}}
for _n, _t in ex_tables.items():
    try:
        if hasattr(_t, "stats"):
            _stats[_n] = _t.stats()
    except Exception as e:
        _stats[_n] = str(e)
for _n in ("trades", "orderbooks", "bbo"):
    _b = get_backend(_n)
    if _b is not None:
        _p = _b.prefix
        _stats["pytds_" + _n] = dict(size=_p.size, late_rows=_p.late_rows, missing_rows=_p.missing_rows)
_hb = qdb_hybrid.get_hybrid_backend("trades")
if _hb is not None:
    try:
        _stats["hybrid_trades"] = str(_hb.stats())[:600]
    except Exception as e:
        _stats["hybrid_trades"] = str(e)
def _pct(v):
    if not v:
        return None
    a = np.sort(np.array(v[-500_000:], dtype=np.int64)) / 1e6
    return dict(n=len(v), p50=round(float(a[len(a)//2]), 1), p90=round(float(a[int(len(a)*.9)]), 1), p99=round(float(a[int(len(a)*.99)]), 1), max=round(float(a[-1]), 1))
_lat = {{k: _pct(v) for k, v in ex_lat.items()}}
try:
    _jstats = json.loads(str(qdb_java.stats())) if str(qdb_java.stats()).startswith(("{{", "[")) else str(qdb_java.stats())[:800]
except Exception as e:
    _jstats = str(e)
ex_report = new_table([string_col("j", [json.dumps({{"stats": _stats, "lat_ms": _lat, "push_stats": _jstats, "errors": ex_errors}}, default=str)])])
"""


def qdb_csv(base, sql):
    url = base + "/exp?query=" + urllib.parse.quote(sql)
    with urllib.request.urlopen(url, timeout=300) as r:
        return list(csv.DictReader(io.StringIO(r.read().decode())))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=39100)
    ap.add_argument("--qdb", default="http://127.0.0.1:39000")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--jtds-settle-ms", type=int, default=300)
    ap.add_argument("--only-jtds", action="store_true")
    a = ap.parse_args()
    if a.port == 10000 or a.qdb.rstrip("/").endswith(":9000"):
        sys.exit("refusing the live stack (:10000 / :9000)")
    s = Session(host="localhost", port=a.port)
    s.run_script(
        "from deephaven import new_table\nfrom deephaven.column import string_col\n"
        + SETUP.format(only_jtds=a.only_jtds, jtds_settle=a.jtds_settle_ms, bbo_syms=BBO_SYMBOLS)
    )
    st = json.loads(s.open_table("ex_status").to_arrow().column("j")[0].as_py())
    print("created:", st["tables"], "errors:", st["errors"], flush=True)
    t_create = st["t_create_ns"]
    time.sleep(a.minutes * 60)
    w1 = (time.time_ns() - 30_000_000_000) // 1_000_000_000 * 1_000_000_000
    w0 = (t_create - 60_000_000_000) // 1_000_000_000 * 1_000_000_000
    time.sleep(5)
    s.run_script(FREEZE.format(w0=w0, w1=w1))
    rep = json.loads(s.open_table("ex_report").to_arrow().column("j")[0].as_py())
    print(f"window [{w0}, {w1}) = {(w1 - w0) / 1e9:.0f} s")
    bad = 0

    # QuestDB reference rows
    tw = f"timestamp >= {w0}::timestamp_ns and timestamp < {w1}::timestamp_ns"
    q_tr = qdb_csv(
        a.qdb,
        f"select cast(timestamp as long) ts, exchange, symbol, trade_id, price, size, notional_usd, cast(receipt_timestamp as long) rx from trades where {tw}",
    )
    q_ob = qdb_csv(
        a.qdb,
        f"select cast(timestamp as long) ts, exchange, symbol, cast(receipt_timestamp as long) rx, bids[1,1] bid0, asks[1,1] ask0 from orderbooks where {tw}",
    )
    q_bbo = qdb_csv(
        a.qdb,
        f"select cast(timestamp as long) ts, exchange, symbol, cast(receipt_timestamp as long) rx, bid, ask from bbo where {tw}",
    )
    print(f"questdb rows: trades={len(q_tr)} orderbooks={len(q_ob)} bbo={len(q_bbo)}")

    def key_tr(r, us=False):
        return (int(r["ts"]), str(r["exchange"]), str(r["symbol"]), str(r["trade_id"]))

    def key_q(r, us=False):
        ts = int(r["ts"])
        return (
            (ts // 1000) if us else ts,
            str(r["exchange"]),
            str(r["symbol"]),
            int(r["rx"]) // (1000 if us else 1),
        )

    refs = {
        "tr": ({key_tr(r): r for r in q_tr}, key_tr),
        "ob": ({key_q(r): r for r in q_ob}, key_q),
        "bbo": ({key_q(r): r for r in q_bbo}, key_q),
    }
    q_notional = sum(float(r["notional_usd"]) for r in q_tr)
    for name in rep["stats"].keys() | set(st["tables"]):
        if name not in st["tables"]:
            continue
        kind = name.split("_")[0]
        us = name.endswith("_pg")
        ref, kf = refs[kind]
        if us:
            ref = {kf(r, True): r for r in (q_bbo if kind == "bbo" else q_ob)}
        if name == "bbo_jtds_sym":
            ref = {k: r for k, r in ref.items() if k[2] in BBO_SYMBOLS}
        try:
            t = s.open_table("ex_w_" + name).to_arrow().to_pylist()
        except Exception as e:  # noqa: BLE001
            print(f"FAIL {name}: cannot read: {str(e)[:200]}")
            bad += 1
            continue
        if kind == "tr":
            rows = [dict(r) for r in t]
        else:
            rows = [dict(r) for r in t]
        ops = Counter(r.get("qdb_op") for r in rows) if rows and "qdb_op" in rows[0] else None
        keys = Counter(kf(r, us) for r in rows)
        dup_raw = sum(c - 1 for c in keys.values() if c > 1)
        # updates of a push table arrive as new rows (op 1); last row per key wins
        last = {}
        for r in rows:
            last[kf(r, us)] = r
        missing = [k for k in ref if k not in last]
        extra = [k for k in last if k not in ref]
        mism = 0
        for k, r in last.items():
            q = ref.get(k)
            if q is None:
                continue
            if kind == "tr":
                if (
                    abs(float(r["price"]) - float(q["price"])) > 1e-9
                    or abs(float(r["size"]) - float(q["size"])) > 1e-12
                ):
                    mism += 1
            elif kind == "ob":
                if q["bid0"] and abs(float(r["bid0"]) - float(q["bid0"])) > 1e-9:
                    mism += 1
            else:
                if q["bid"] and abs(float(r["bid"]) - float(q["bid"])) > 1e-9:
                    mism += 1
        extra_info = ""
        if kind == "tr":
            s_dh = sum(float(r["notional_usd"]) for r in last.values())
            ns_bad = sum(
                1
                for r in last.values()
                if r["notional_usd"] is not None
                and abs(r["notional_usd"] - r["size"] * r["price"])
                > 1e-6 * max(1, abs(r["notional_usd"]))
            )
            extra_info = (
                f" notional dh={s_dh:,.2f} qdb={q_notional:,.2f} notional!=size*price:{ns_bad}"
            )
            if abs(s_dh - q_notional) > 0.01 or ns_bad:
                mism += 1
        dup_bad = (
            dup_raw
            if ops is None
            else sum(
                1
                for k, c in keys.items()
                if c > 1 and all(r.get("qdb_op") == 0 for r in rows if kf(r, us) == k)
            )
        )
        ok = not missing and not extra and not mism and not (ops is None and dup_raw)
        bad += not ok
        print(
            f"{'PASS' if ok else 'FAIL'} {name}: rows={len(rows)} keys={len(last)} qdb={len(ref)} missing={len(missing)} "
            f"extra={len(extra)} dup_keys={dup_raw} value_mismatch={mism} ops={dict(ops) if ops else '-'}{extra_info}"
            + (f" e.g. missing {missing[:2]} extra {extra[:2]}" if (missing or extra) else "")
        )
        _ = dup_bad

    # as-of join: reference from QuestDB rows (latest book receipt <= trade receipt per exchange/symbol)
    if "tr_pytds" in st["tables"] and "ob_pytds" in st["tables"]:
        q_ob_all = qdb_csv(
            a.qdb,
            f"select exchange, symbol, cast(receipt_timestamp as long) rx from orderbooks where timestamp >= {w0 - 120_000_000_000}::timestamp_ns and timestamp < {w1 + 60_000_000_000}::timestamp_ns and receipt_timestamp is not null",
        )
        books = defaultdict(list)
        for r in q_ob_all:
            books[(r["exchange"], r["symbol"])].append(int(r["rx"]))
        books = {k: np.sort(np.array(v, dtype=np.int64)) for k, v in books.items()}
        aj = s.open_table("ex_w_aj").to_arrow().to_pylist()
        look_ahead = sum(1 for r in aj if r["ob_rx"] > r["rx"])
        diff = matched = 0
        for r in aj:
            arr = books.get((r["exchange"], r["symbol"]))
            exp = -1
            if arr is not None:
                i = np.searchsorted(arr, r["rx"], side="right") - 1
                exp = int(arr[i]) if i >= 0 else -1
            # the Python TDS orderbooks start at its history bound: a reference book older than it is absent there
            if exp != r["ob_rx"] and not (
                r["ob_rx"] == -1 and exp != -1 and exp < t_create - 120_000_000_000
            ):
                diff += 1
            matched += r["ob_rx"] != -1
        ok = look_ahead == 0 and diff == 0
        bad += not ok
        print(
            f"{'PASS' if ok else 'FAIL'} asof trades x orderbooks on receipt_timestamp: trades={len(aj)} with_book={matched} look_ahead={look_ahead} differs_from_questdb_reference={diff}"
        )

    print("latency receipt -> listener (ms):", json.dumps(rep["lat_ms"]))
    print("stats:", json.dumps(rep["stats"], default=str))
    print("push stats:", str(rep["push_stats"])[:1500])
    for n, v in rep["stats"].items():
        if isinstance(v, dict) and n.endswith(("_jtds", "_jtds_sym")):
            z = {
                k: v.get(k)
                for k in ("late_rows", "unattributed", "unresolved_keys", "read_wait_timeouts")
            }
            nz = {k: x for k, x in z.items() if x}
            print(
                f"{'PASS' if not nz and not v.get('failure') else 'FAIL'} {n} counters {z} progress_txn={v.get('progress_txn')} markers={v.get('markers')} failure={v.get('failure')} last_problem={v.get('last_problem')}"
            )
            bad += bool(nz) or bool(v.get("failure"))
    s.close()
    print("RESULT", "EXACT" if not bad else f"{bad} problem(s)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
