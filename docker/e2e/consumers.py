#!/usr/bin/env python3
"""Ingest -> dashboard matrix on the DISPOSABLE stack: for every table and every Deephaven consumer of it,
a sample of rows taken from the e2e QuestDB (the latest row per exchange/symbol, or the latest closed
bucket of a view) must appear in the Deephaven table with the same values within --wait seconds; the
observed delay (QuestDB sample -> all sample rows present in Deephaven) is reported. Then the dashboard
state tables are checked (crossarb, perps, ingest, trades chart candles vs QuestDB SAMPLE BY).

Run after docker/e2e/run_notebooks.py (it reuses the globals the notebooks bind).
    uv run --no-project --with pydeephaven==43.1.0 --with pyarrow==26.0.0 python consumers.py [--port 39100]
REFUSES port 10000 / :9000. Exit 1 on any FAIL; one line per (table, consumer).
"""

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request

from pydeephaven import Session

QDB = "http://127.0.0.1:39000"
HL = ["BTC-USDC-PERP", "ETH-USDC-PERP", "SOL-USDC-PERP"]

SETUP = r"""
import qdb_java, qdb_feed, qdb_hybrid
from qdb_backend import create_live_table
cs = globals().setdefault("cs", {})
def _cs(name, fn):
    if name not in cs:
        try:
            cs[name] = fn()
        except Exception as e:
            cs[name] = None
            print(f"[consumers] {name}: {type(e).__name__}: {e}")
_cs("tr_blink", lambda: qdb_java.push_table("trades", snapshot="2m", capacity=0).last_by(["exchange", "symbol", "trade_id", "timestamp"]))
_cs("tr_ring", lambda: qdb_java.push_table("trades", snapshot="2m", capacity=100_000))
_cs("tr_append", lambda: qdb_java.push_table("trades", snapshot="2m", capacity=None))
_cs("tr_jtds", lambda: qdb_java.tds_table("trades", history_seconds=600))
_cs("tr_pytds", lambda: create_live_table("trades", history_seconds=600))
_cs("tr_hybrid", lambda: qdb_hybrid.create_hybrid_table("trades", history_seconds=600))
_cs("tr_feed", lambda: qdb_feed.feed_table("trades", history_seconds=120))
_cs("ob_ring", lambda: qdb_java.push_table("orderbooks", snapshot="1m", capacity=50_000))
_cs("ob_jtds", lambda: qdb_java.tds_table("orderbooks", history_seconds=600))
_cs("ob_pytds", lambda: create_live_table("orderbooks", history_seconds=900))
_cs("bbo_ring", lambda: qdb_java.push_table("bbo", snapshot="1m", capacity=50_000))
_cs("bbo_jtds_sym", lambda: qdb_java.tds_table("bbo", history_seconds=600, symbols=HL_SYMS))
_cs("bbo_pytds", lambda: create_live_table("bbo", history_seconds=600))
_cs("liq_ring", lambda: qdb_java.push_table("perps_liquidity", snapshot="1m", capacity=20_000))
_cs("liq_jtds", lambda: qdb_java.tds_table("perps_liquidity", history_seconds=600))
_cs("ob1s_feed", lambda: qdb_feed.feed_query("select timestamp, exchange, symbol, bids[1,1] bid0, asks[1,1] ask0 from orderbooks_1s where timestamp > dateadd('m', -3, now())", key_columns=["timestamp", "exchange", "symbol"], poll_seconds=1.0, capacity=50_000))
_cs("ih_feed", lambda: qdb_feed.feed_query("select * from ingest_health", key_columns=["worker", "channel"], poll_seconds=2.0))
_cs("liq1m_feed", lambda: qdb_feed.feed_query("select timestamp, exchange, symbol, mid, samples from perps_liquidity_1m where timestamp > dateadd('m', -5, now())", key_columns=["timestamp", "exchange", "symbol"], poll_seconds=2.0))
cs["pd_liq"] = globals().get("pd_liq"); cs["pd_series"] = globals().get("pd_series"); cs["pd_liq_hist"] = globals().get("pd_liq_hist")
cs["ingest_health"] = globals().get("ingest_health"); cs["trades_live"] = globals().get("trades_live")
cs["ca_push"] = globals().get("ca_push"); cs["ca_bbo_push"] = globals().get("ca_bbo_push")
_cs("ca_push_last", lambda: ca_push.last_by(["exchange", "symbol", "receipt_timestamp"]))
_cs("ca_bbo_last", lambda: ca_bbo_push.last_by(["exchange", "symbol", "receipt_timestamp"]))
"""

TR_V = [
    "ts = epochNanos(timestamp)",
    "exchange = (String) exchange",
    "symbol = (String) symbol",
    "trade_id = (String) trade_id",
    "price",
    "size",
]
OB_V = [
    "ts = epochNanos(timestamp)",
    "exchange = (String) exchange",
    "symbol = (String) symbol",
    "rx = epochNanos(receipt_timestamp)",
    "bid0 = ((double[][]) bids)[0][0]",
    "ask0 = ((double[][]) asks)[0][0]",
]
BBO_V = [
    "ts = epochNanos(timestamp)",
    "exchange = (String) exchange",
    "symbol = (String) symbol",
    "rx = epochNanos(receipt_timestamp)",
    "bid",
    "ask",
]
LIQ_V = [
    "ts = epochNanos(timestamp)",
    "exchange = (String) exchange",
    "symbol = (String) symbol",
    "rx = epochNanos(receipt_timestamp)",
    "mid",
    "bid_usd_10bp",
]

TR_Q = "select cast(timestamp as long) ts, exchange, symbol, trade_id, price, size from trades where timestamp > dateadd('m', -3, now()) latest on timestamp partition by exchange, symbol"
OB_Q = "select cast(timestamp as long) ts, exchange, symbol, cast(receipt_timestamp as long) rx, bids[1,1] bid0, asks[1,1] ask0 from orderbooks where timestamp > dateadd('m', -1, now()) latest on timestamp partition by exchange, symbol"
BBO_Q = "select cast(timestamp as long) ts, exchange, symbol, cast(receipt_timestamp as long) rx, bid, ask from bbo where timestamp > dateadd('m', -1, now()) latest on timestamp partition by exchange, symbol"
LIQ_Q = "select cast(timestamp as long) ts, exchange, symbol, cast(receipt_timestamp as long) rx, mid, bid_usd_10bp from perps_liquidity where timestamp > dateadd('m', -1, now()) latest on timestamp partition by exchange, symbol"

# (table, consumer, cs key, view, QuestDB sample sql, key cols, value cols, sample filter)
CASES = [
    (
        "trades",
        "push blink (last_by)",
        "tr_blink",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "trades",
        "push ring",
        "tr_ring",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "trades",
        "push appendOnly",
        "tr_append",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "trades",
        "Java TDS",
        "tr_jtds",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "trades",
        "Python TDS (qdb_backend)",
        "tr_pytds",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "trades",
        "hybrid (qdb_hybrid)",
        "tr_hybrid",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "trades",
        "qdb_feed.feed_table",
        "tr_feed",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "trades",
        "trades_chart_live trades_live (Py TDS)",
        "trades_live",
        TR_V,
        TR_Q,
        ["ts", "exchange", "symbol", "trade_id"],
        ["price", "size"],
        None,
    ),
    (
        "orderbooks",
        "push ring",
        "ob_ring",
        OB_V,
        OB_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid0", "ask0"],
        None,
    ),
    (
        "orderbooks",
        "Java TDS (double[][])",
        "ob_jtds",
        OB_V,
        OB_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid0", "ask0"],
        None,
    ),
    (
        "orderbooks",
        "Python TDS (double[][])",
        "ob_pytds",
        OB_V,
        OB_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid0", "ask0"],
        None,
    ),
    (
        "orderbooks",
        "crossarb push blink (symbols=)",
        "ca_push_last",
        OB_V,
        OB_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid0", "ask0"],
        "perp_linear",
    ),
    (
        "bbo",
        "push ring",
        "bbo_ring",
        BBO_V,
        BBO_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid", "ask"],
        None,
    ),
    (
        "bbo",
        "Java TDS symbols=",
        "bbo_jtds_sym",
        BBO_V,
        BBO_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid", "ask"],
        "hl",
    ),
    (
        "bbo",
        "Python TDS",
        "bbo_pytds",
        BBO_V,
        BBO_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid", "ask"],
        None,
    ),
    (
        "bbo",
        "crossarb push blink (symbols=)",
        "ca_bbo_last",
        BBO_V,
        BBO_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["bid", "ask"],
        "hl",
    ),
    (
        "perps_liquidity",
        "push ring",
        "liq_ring",
        LIQ_V,
        LIQ_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["mid", "bid_usd_10bp"],
        None,
    ),
    (
        "perps_liquidity",
        "Java TDS",
        "liq_jtds",
        LIQ_V,
        LIQ_Q,
        ["ts", "exchange", "symbol", "rx"],
        ["mid", "bid_usd_10bp"],
        None,
    ),
]
# latest-state consumers (feed_query / last_by): the DH row of a key must reach the sample's timestamp
LATEST = [
    (
        "perps_liquidity",
        "perps_dashboard pd_liq (feed_query LATEST ON)",
        "pd_liq",
        [
            "ts = epochNanos(timestamp)",
            "exchange = (String) exchange",
            "symbol = (String) symbol",
            "mid",
        ],
        "select cast(timestamp as long) ts, exchange, symbol, mid from perps_liquidity latest on timestamp partition by exchange, symbol",
        ["exchange", "symbol"],
        ["mid"],
    ),
    (
        "ingest_stats",
        "ingest_dashboard ingest_health (push last_by)",
        "ingest_health",
        [
            "ts = epochNanos(timestamp)",
            "exchange = (String) worker",
            "symbol = (String) channel",
            "rows_per_s",
        ],
        "select cast(timestamp as long) * 1000 ts, worker exchange, channel symbol, rows_per_s from ingest_stats where timestamp > dateadd('m', -2, now()) latest on timestamp partition by worker, channel",
        ["exchange", "symbol"],
        ["rows_per_s"],
    ),
    (
        "ingest_health (view)",
        "qdb_feed.feed_query",
        "ih_feed",
        [
            "ts = epochNanos(timestamp)",
            "exchange = (String) worker",
            "symbol = (String) channel",
            "rows_per_s",
        ],
        "select cast(timestamp as long) * 1000 ts, worker exchange, channel symbol, rows_per_s from ingest_health",
        ["exchange", "symbol"],
        ["rows_per_s"],
    ),
]
# closed buckets of views (each key = one bucket)
BUCKETS = [
    (
        "perps_trades_10s (view)",
        "perps_dashboard pd_series (feed_query)",
        "pd_series",
        [
            "ts = epochNanos(timestamp)",
            "exchange = (String) exchange",
            "symbol = (String) symbol",
            "notional_usd",
            "trades",
        ],
        "select cast(timestamp as long) ts, exchange, symbol, notional_usd, trades from perps_trades_10s where timestamp >= timestamp_floor('10s', dateadd('s', -40, now())) and timestamp < timestamp_floor('10s', dateadd('s', -20, now()))",
        ["ts", "exchange", "symbol"],
        ["notional_usd", "trades"],
    ),
    (
        "orderbooks_1s (view)",
        "qdb_feed.feed_query",
        "ob1s_feed",
        [
            "ts = epochNanos(timestamp)",
            "exchange = (String) exchange",
            "symbol = (String) symbol",
            "bid0",
            "ask0",
        ],
        "select cast(timestamp as long) ts, exchange, symbol, bids[1,1] bid0, asks[1,1] ask0 from orderbooks_1s where timestamp >= timestamp_floor('s', dateadd('s', -15, now())) and timestamp < timestamp_floor('s', dateadd('s', -10, now()))",
        ["ts", "exchange", "symbol"],
        ["bid0", "ask0"],
    ),
    (
        "perps_liquidity_1m (view)",
        "perps_dashboard pd_liq_hist (feed_query)",
        "pd_liq_hist",
        [
            "ts = epochNanos(timestamp)",
            "exchange = (String) exchange",
            "symbol = (String) symbol",
            "spread_bps",
        ],
        "select cast(timestamp as long) ts, exchange, symbol, spread_bps from perps_liquidity_1m where timestamp >= timestamp_floor('m', dateadd('m', -3, now())) and timestamp < timestamp_floor('m', dateadd('m', -1, now()))",
        ["ts", "exchange", "symbol"],
        ["spread_bps"],
    ),
    (
        "perps_liquidity_1m (view)",
        "qdb_feed.feed_query",
        "liq1m_feed",
        [
            "ts = epochNanos(timestamp)",
            "exchange = (String) exchange",
            "symbol = (String) symbol",
            "mid",
            "samples",
        ],
        "select cast(timestamp as long) ts, exchange, symbol, mid, samples from perps_liquidity_1m where timestamp >= timestamp_floor('m', dateadd('m', -3, now())) and timestamp < timestamp_floor('m', dateadd('m', -1, now()))",
        ["ts", "exchange", "symbol"],
        ["mid", "samples"],
    ),
]


def qdb(sql):
    with urllib.request.urlopen(QDB + "/exec?query=" + urllib.parse.quote(sql), timeout=60) as r:
        d = json.loads(r.read())
    if "error" in d:
        raise RuntimeError(f"{d['error']}: {sql[:200]}")
    cols = [c["name"] for c in d["columns"]]
    return [dict(zip(cols, row)) for row in d["dataset"]]


def close(a, b):
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, str) or isinstance(b, str):
        return str(a) == str(b)
    return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(b)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=39100)
    ap.add_argument("--wait", type=float, default=20)
    ap.add_argument("--only")
    a = ap.parse_args()
    if a.port == 10000:
        sys.exit("refusing the live Deephaven")
    s = Session(host="localhost", port=a.port)
    s.run_script(f"HL_SYMS = {HL!r}\n" + SETUP)
    time.sleep(20)  # snapshots / history loads
    out, bad = [], 0

    def fetch(key, view, where=None):
        expr = (
            f"cs[{key!r}]" if not key.startswith(("pd_", "ingest_health", "trades_live")) else key
        )
        w = f".where({where!r})" if where else ""
        s.run_script(f"cs_v = ({expr}){w}.view({view!r})")
        return s.open_table("cs_v").to_arrow().to_pylist()

    def report(table, consumer, ok, msg):
        nonlocal bad
        bad += not ok
        out.append((table, consumer, "PASS" if ok else "FAIL", msg))
        print(f"{'PASS' if ok else 'FAIL'} | {table} | {consumer} | {msg}", flush=True)

    for table, consumer, key, view, qsql, keys, vals, filt in CASES:
        if a.only and a.only not in key:
            continue
        sample = qdb(qsql)
        if filt == "hl":
            sample = [r for r in sample if r["symbol"] in HL]
        elif filt == "perp_linear":
            sample = [r for r in sample if r["symbol"].endswith(("-USDT-PERP", "-USDC-PERP"))]
        t0 = time.time()
        lo = min(int(r["ts"]) for r in sample) - 1_000_000_000 if sample else 0
        want = {tuple(r[k] for k in keys): r for r in sample}
        got, missing, mism = {}, set(want), 0
        try:
            while True:
                rows = fetch(key, view, f"timestamp >= epochNanosToInstant({lo}L)")
                got = {tuple(r[k] for k in keys): r for r in rows}
                missing = {k for k in want if k not in got}
                if not missing or time.time() - t0 > a.wait:
                    break
                time.sleep(0.5)
            mism = sum(
                1 for k in want if k in got and not all(close(got[k][v], want[k][v]) for v in vals)
            )
            ok = bool(sample) and not missing and not mism
            report(
                table,
                consumer,
                ok,
                f"sample={len(sample)} (latest per exchange/symbol) missing={len(missing)} value_mismatch={mism} "
                f"delay<={time.time() - t0:.1f}s"
                + (f" e.g. {sorted(missing)[:2]}" if missing else ""),
            )
        except Exception as e:  # noqa: BLE001
            report(table, consumer, False, f"error: {str(e)[:250]}")

    for table, consumer, key, view, qsql, keys, vals in LATEST:
        sample = qdb(qsql)
        t0 = time.time()
        try:
            while True:
                got = {tuple(r[k] for k in keys): r for r in fetch(key, view)}
                late = [
                    k
                    for k, r in ((tuple(r[k] for k in keys), r) for r in sample)
                    if k not in got or got[k]["ts"] < int(r["ts"])
                ]
                if not late or time.time() - t0 > a.wait:
                    break
                time.sleep(0.5)
            mism = sum(
                1
                for r in sample
                if (k := tuple(r[x] for x in keys)) in got
                and got[k]["ts"] == int(r["ts"])
                and not all(close(got[k][v], r[v]) for v in vals)
            )
            report(
                table,
                consumer,
                bool(sample) and not late and not mism,
                f"keys={len(sample)} behind={len(late)} value_mismatch={mism} delay<={time.time() - t0:.1f}s",
            )
        except Exception as e:  # noqa: BLE001
            report(table, consumer, False, f"error: {str(e)[:250]}")

    for table, consumer, key, view, qsql, keys, vals in BUCKETS:
        sample = qdb(qsql)
        t0 = time.time()
        want = {tuple(r[k] for k in keys): r for r in sample}
        lo = min(int(r["ts"]) for r in sample) if sample else 0
        try:
            while True:
                got = {
                    tuple(r[k] for k in keys): r
                    for r in fetch(key, view, f"timestamp >= epochNanosToInstant({lo}L)")
                }
                missing = [k for k in want if k not in got]
                mism = [
                    k
                    for k in want
                    if k in got and not all(close(got[k][v], want[k][v]) for v in vals)
                ]
                if (not missing and not mism) or time.time() - t0 > a.wait:
                    break
                time.sleep(1)
            report(
                table,
                consumer,
                bool(sample) and not missing and not mism,
                f"closed buckets={len(sample)} missing={len(missing)} value_mismatch={len(mism)} delay<={time.time() - t0:.1f}s"
                + (
                    f" e.g. {mism[:1]} dh={[got[k] for k in mism[:1]]} qdb={[want[k] for k in mism[:1]]}"
                    if mism
                    else ""
                ),
            )
        except Exception as e:  # noqa: BLE001
            report(table, consumer, False, f"error: {str(e)[:250]}")

    # ---- dashboard state ----
    try:
        s.run_script("cs_v = ca_latest.view(['Symbol', 'Venue', 'TsNs', 'Bid', 'Ask'])")
        lat = s.open_table("cs_v").to_arrow().to_pylist()
        now = time.time_ns()
        per = {}
        for r in lat:
            per.setdefault(r["Symbol"], set()).add(r["Venue"].split(" (")[0])
        fresh = sum(1 for r in lat if now - r["TsNs"] < 30e9)
        rx = [r["TsNs"] for r in lat][:60]
        ob = (
            qdb(
                f"select cast(receipt_timestamp as long) rx, bids[1,1] b from orderbooks where receipt_timestamp in ({','.join(f'{x}::timestamp_ns' for x in rx)})"
            )
            if rx
            else []
        )
        bb = (
            qdb(
                f"select cast(receipt_timestamp as long) rx, bid b from bbo where receipt_timestamp in ({','.join(f'{x}::timestamp_ns' for x in rx)})"
            )
            if rx
            else []
        )
        ref = {}
        for r in ob + bb:
            ref.setdefault(int(r["rx"]), set()).add(round(float(r["b"]), 9))
        vm = sum(
            1
            for r in lat[:60]
            if int(r["TsNs"]) in ref and round(r["Bid"], 9) not in ref[int(r["TsNs"])]
        )
        found = sum(1 for r in lat[:60] if int(r["TsNs"]) in ref)
        ok = (
            all(len(v) >= 5 for v in per.values())
            and len(per) >= 3
            and vm == 0
            and found >= len(lat[:60]) * 0.9
        )
        report(
            "orderbooks+bbo",
            "crossarb ca_latest",
            ok,
            f"venues per underlying {{{', '.join(f'{k}: {len(v)}' for k, v in sorted(per.items()))}}} rows={len(lat)} fresh<30s={fresh} bid==QuestDB row of same receipt_timestamp: {found - vm}/{found} (found {found}/{len(lat[:60])})",
        )
        for name, cond in [
            ("ca_pairs_raw", "true"),
            ("ca_samples", "!isNull(AskTs)"),
            ("ca_episodes", "true"),
            ("ca_log", "true"),
        ]:
            s.run_script(f"cs_v = {name}.where({cond!r}).update_view('K = 1').count_by('N', 'K')")
            n = (s.open_table("cs_v").to_arrow().to_pylist() or [{"N": 0}])[0]["N"]
            report("orderbooks+bbo", f"crossarb {name}", n > 0, f"rows={n}")
        s.run_script(
            "cs_v = ca_views['BTC']['pairs'].view(['Pair', 'NetBps', 'GrossBps', 'Status'])"
        )
        pr = s.open_table("cs_v").to_arrow().to_pylist()
        okp = len(pr) >= 20 and all(
            r["NetBps"] is not None and -500 < r["NetBps"] < 500 for r in pr
        )
        report(
            "orderbooks+bbo",
            "crossarb BTC pairs edges",
            okp,
            f"pairs={len(pr)} NetBps range [{min((r['NetBps'] for r in pr), default=None)}, {max((r['NetBps'] for r in pr), default=None)}] statuses={sorted({r['Status'] for r in pr})}",
        )
    except Exception as e:  # noqa: BLE001
        report("orderbooks+bbo", "crossarb", False, f"error: {str(e)[:250]}")

    # perps dashboard: every pd_feed table vs its own SQL run in QuestDB now
    try:
        s.run_script(
            "import json as _j\nfrom deephaven import new_table\nfrom deephaven.column import string_col\ncs_v = new_table([string_col('j', [_j.dumps({k: [v[0][0], list(v[0][1])] for k, v in qdb_feed._pd_feeds.items()})])])"
        )
        feeds = json.loads(s.open_table("cs_v").to_arrow().column("j")[0].as_py())
        for name, (sql, keys) in sorted(feeds.items()):
            q = qdb(sql)
            s.run_script(f"cs_v = {name}")
            d = s.open_table("cs_v").to_arrow().to_pylist()
            kq = {
                tuple(str(r[k]) for k in keys if "timestamp" not in k and "bucket" not in k)
                for r in q
            }
            kd = {
                tuple(str(r[k]) for k in keys if "timestamp" not in k and "bucket" not in k)
                for r in d
            }
            num = [
                c
                for c in (q[0].keys() if q else [])
                if c in (d[0] if d else {}) and isinstance(q[0][c], float)
            ]
            # sane values: same key set; for a numeric column the medians agree within 20%
            dev = []
            for c in num[:6]:
                vq = sorted(float(r[c]) for r in q if r[c] is not None)
                vd = sorted(float(r[c]) for r in d if r[c] is not None)
                if vq and vd:
                    mq, md = vq[len(vq) // 2], vd[len(vd) // 2]
                    if abs(mq - md) > 0.2 * max(abs(mq), 1e-9) + 1e-6:
                        dev.append(f"{c}: dh {md:.4g} vs qdb {mq:.4g}")
            ok = bool(d) and kq <= kd | kq and len(kd & kq) >= 0.9 * len(kq) and not dev
            report(
                "perps views/trades",
                f"perps_dashboard {name}",
                ok,
                f"rows dh={len(d)} qdb={len(q)} keys common={len(kd & kq)}/{len(kq)} medians {'ok' if not dev else dev[:2]}",
            )
        for name in ("pd_registry",):
            s.run_script(f"cs_v = {name}")
            report(
                "perps",
                f"perps_dashboard {name}",
                s.open_table("cs_v").to_arrow().num_rows > 0,
                "rows>0",
            )
    except Exception as e:  # noqa: BLE001
        report("perps", "perps_dashboard", False, f"error: {str(e)[:250]}")

    # ingest dashboard: one row per worker/channel, small age
    try:
        s.run_script(
            "cs_v = ingest_health.view(['worker = (String) worker', 'channel = (String) channel', 'age_s', 'status'])"
        )
        ih = s.open_table("cs_v").to_arrow().to_pylist()
        q = qdb(
            "select worker, channel from ingest_stats where timestamp > dateadd('m', -1, now()) group by worker, channel"
        )
        cur = {(r["worker"], r["channel"]) for r in q}
        rows_cur = [r for r in ih if (r["worker"], r["channel"]) in cur]
        ok = len(rows_cur) == len(cur) and all(r["age_s"] < 30 for r in rows_cur)
        report(
            "ingest_stats",
            "ingest_dashboard ingest_health rows",
            ok,
            f"current worker/channels qdb={len(cur)} dh={len(rows_cur)} (dh total {len(ih)}) max age_s={max((r['age_s'] for r in rows_cur), default=None):.1f} statuses={sorted({r['status'] for r in ih})}",
        )
    except Exception as e:  # noqa: BLE001
        report("ingest_stats", "ingest_dashboard", False, f"error: {str(e)[:250]}")

    # trades chart: 1-minute candles of trades_live (the chart's Py TDS source) vs QuestDB, last closed minute
    try:
        m1 = (time.time_ns() // 60_000_000_000 - 1) * 60_000_000_000
        m0 = m1 - 60_000_000_000
        s.run_script(
            "from deephaven import agg\n"
            f"cs_v = trades_live.where(['timestamp >= epochNanosToInstant({m0}L)', 'timestamp < epochNanosToInstant({m1}L)', "
            "'exchange in `COINBASE`, `BITSTAMP`, `KRAKEN`', 'symbol in `BTC-USD`, `ETH-USD`, `AVAX-USD`, `SOL-USD`'])"
            ".update_view(['symbol = (String) symbol'])"
            ".agg_by([agg.first('o = price'), agg.max_('h = price'), agg.min_('l = price'), agg.last('c = price'), agg.sum_('v = size'), agg.count_('n')], by=['symbol'])"
        )
        d = {r["symbol"]: r for r in s.open_table("cs_v").to_arrow().to_pylist()}
        q = {
            r["symbol"]: r
            for r in qdb(
                f"select symbol, first(price) o, max(price) h, min(price) l, last(price) c, sum(size) v, count() n from trades "
                f"where timestamp >= {m0}::timestamp_ns and timestamp < {m1}::timestamp_ns and exchange in ('COINBASE','BITSTAMP','KRAKEN') "
                "and symbol in ('BTC-USD','ETH-USD','AVAX-USD','SOL-USD') group by symbol"
            )
        }
        bad_s = [
            k
            for k in q
            if k not in d
            or int(d[k]["n"]) != int(q[k]["n"])
            or not all(close(d[k][c], q[k][c]) for c in ("h", "l"))
            or abs(d[k]["v"] - q[k]["v"]) > 1e-6 * max(1, q[k]["v"])
        ]
        report(
            "trades",
            "trades_chart_live candles (1m OHLCV of trades_live)",
            bool(q) and not bad_s,
            f"symbols qdb={sorted(q)} dh={sorted(d)} mismatched={bad_s} (o/c order within a ts tie not compared)",
        )
    except Exception as e:  # noqa: BLE001
        report("trades", "trades_chart_live candles", False, f"error: {str(e)[:250]}")

    s.close()
    print(json.dumps(out))
    print("RESULT", "ALL PASS" if not bad else f"{bad} FAIL")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
