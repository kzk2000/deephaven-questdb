"""Exactness of the probe's Java TDS tables (smooth_probe.py start) against QuestDB over a closed window.
python smooth_exact.py [--port 39100] [--qdb http://127.0.0.1:39000] [--minutes 8]"""

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request

from pydeephaven import Session

BBO = "'BTC-USDC-PERP','ETH-USDC-PERP','BTC-USD','ETH-USD'"

SERVER = r"""
from deephaven import agg
_w = "timestamp >= '{w0}' && timestamp < '{w1}'"
ex = {{}}
tr = sp_t["tr_tds"].where(_w)
ex["trades"] = tr.agg_by([agg.count_("n"), agg.sum_(["notional=notional_usd", "px=price"]),
                          agg.count_distinct("keys=trade_id")])
ex["trades_dupkeys"] = tr.count_by("c", ["exchange", "symbol", "trade_id"]).where("c > 1").agg_by([agg.count_("n")])
ex["orderbooks"] = sp_t["ob_tds"].where(_w).view(["b0 = ((double[][]) bids)[0][0]", "a0 = ((double[][]) asks)[0][0]"]) \
    .agg_by([agg.count_("n"), agg.sum_(["b0", "a0"])])
ex["bbo"] = sp_t["bbo_tds"].where(_w).agg_by([agg.count_("n"), agg.sum_(["bid", "ask"])])
ex["perps_liquidity"] = sp_t["liq_tds"].where(_w).agg_by([agg.count_("n"), agg.sum_(["mid", "spread_bps"])])
# positions: the TDS row order inside the window, as (stamp, exchange, symbol, key)
ex["pos_trades"] = sp_t["tr_tds"].where(_w).view(["ts=epochNanos(timestamp)", "exchange", "symbol", "kk=trade_id"])
for _n, _src in (("orderbooks", "ob_tds"), ("bbo", "bbo_tds"), ("perps_liquidity", "liq_tds")):
    ex["pos_" + _n] = sp_t[_src].where(_w).view(["ts=epochNanos(timestamp)", "exchange", "symbol",
                                                 "kk=String.valueOf(epochNanos(receipt_timestamp))"])
ex_out = None
"""


def q(base, sql):
    u = f"{base}/exec?" + urllib.parse.urlencode({"query": sql})
    d = json.load(urllib.request.urlopen(u, timeout=60))
    return dict(zip([c["name"] for c in d["columns"]], d["dataset"][0]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=39100)
    ap.add_argument("--qdb", default="http://127.0.0.1:39000")
    ap.add_argument("--minutes", type=float, default=8)
    a = ap.parse_args()
    if a.port == 10000 or a.qdb.endswith(":9000"):
        sys.exit("refusing the live stack")
    now = time.time()
    w1 = int(now - 20)
    w0 = int(w1 - a.minutes * 60)
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000000000Z", time.gmtime(t))  # noqa: E731
    s = Session(host="localhost", port=a.port)
    s.run_script(SERVER.format(w0=iso(w0), w1=iso(w1)))
    dh = {}
    for k in ("trades", "trades_dupkeys", "orderbooks", "bbo", "perps_liquidity"):
        s.run_script(f"ex_out = ex['{k}']")
        t = s.open_table("ex_out").to_arrow()
        dh[k] = {c: t.column(c)[0].as_py() for c in t.column_names} if t.num_rows else {}
    tw = f"timestamp >= '{iso(w0)}' and timestamp < '{iso(w1)}'"
    qd = {
        "trades": q(
            a.qdb,
            f"select count() n, sum(notional_usd) notional, sum(price) px, count_distinct(trade_id) keys from trades where {tw}",
        ),
        "orderbooks": q(
            a.qdb,
            f"select count() n, sum(bids[1,1]) b0, sum(asks[1,1]) a0 from orderbooks where {tw}",
        ),
        "bbo": q(
            a.qdb,
            f"select count() n, sum(bid) bid, sum(ask) ask from bbo where {tw} and symbol in ({BBO})",
        ),
        "perps_liquidity": q(
            a.qdb,
            f"select count() n, sum(mid) mid, sum(spread_bps) spread_bps from perps_liquidity where {tw}",
        ),
    }
    ok = True
    for k, ref in qd.items():
        got = dh[k]
        same = all(
            got.get(c) == v
            if isinstance(v, int)
            else abs((got.get(c) or 0) - (v or 0)) <= 1e-6 * max(1.0, abs(v or 0))
            for c, v in ref.items()
        )
        ok &= same
        print(f"{'EXACT' if same else 'DIFF '} {k}: deephaven {got} questdb {ref}")
    for k, key, extra in (
        ("trades", "trade_id", ""),
        ("orderbooks", "cast(receipt_timestamp as long)", ""),
        ("bbo", "cast(receipt_timestamp as long)", f" and symbol in ({BBO})"),
        ("perps_liquidity", "cast(receipt_timestamp as long)", ""),
    ):
        s.run_script(f"ex_out = ex['pos_{k}']")
        t = s.open_table("ex_out").to_arrow()
        d = list(zip(*(t.column(c).to_pylist() for c in ("ts", "exchange", "symbol", "kk"))))
        d = [(int(a), b, c, str(e)) for a, b, c, e in d]
        u = f"{a.qdb}/exp?" + urllib.parse.urlencode(
            {
                "query": f"select cast(timestamp as long) ts, exchange, symbol, {key} k from {k} where {tw}{extra} order by timestamp"
            }
        )
        rows = [
            ln.split(",")
            for ln in urllib.request.urlopen(u, timeout=120).read().decode().splitlines()[1:]
        ]
        r = [(int(x[0]), x[1].strip('"'), x[2].strip('"'), x[3].strip('"')) for x in rows]
        sd, sr = set(d), set(r)
        first = next((i for i, (x, y) in enumerate(zip(d, r)) if x != y), None)
        same = d == r
        ok &= same
        print(
            f"{'EXACT' if same else 'DIFF '} positions {k}: {len(d)} rows deephaven, {len(r)} questdb, "
            f"missing {len(sr - sd)}, extra {len(sd - sr)}, dup {len(d) - len(sd)}, first differing position {first}"
        )
    dup = dh["trades_dupkeys"].get("n", 0)
    print(
        f"{'PASS' if dup == 0 else 'FAIL'} trades duplicate (exchange, symbol, trade_id) in the window: {dup}"
    )
    print(
        f"window {iso(w0)} .. {iso(w1)} ({(w1 - w0) / 60:.0f} min): {'PASS' if ok and dup == 0 else 'FAIL'}"
    )
    sys.exit(0 if ok and dup == 0 else 1)


if __name__ == "__main__":
    main()
