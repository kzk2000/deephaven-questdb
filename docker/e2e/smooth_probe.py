"""Java TDS smoothness probe for the e2e Deephaven (never the live stack).

    python smooth_probe.py start [--ab]      # create the tables + listeners in the e2e server
    python smooth_probe.py report [--reset]  # write + print /data/storage/probe/report.json

Tables: Java TDS trades (history 600 s), orderbooks (900 s), bbo (symbols=), each with a listener that
records receipt_timestamp -> listener age and the gaps between updates, TdsHops per table, and push ring
tables of the same tables for comparison. --ab adds TDS tables with stream_watermark=False (the clock
watermark W = now) on the same stream. A sampler records heap, threads and QuestDB connections every 30 s.
"""

import argparse
import json
import sys

from pydeephaven import Session

SETUP = r"""
import json, os, threading, time
import numpy as np
import jpy
from qdb_live import tds_table, push_table
from deephaven.table_listener import listen
from deephaven import agg

BBO_SYMS = ["BTC-USDC-PERP", "ETH-USDC-PERP", "BTC-USD", "ETH-USD"]
os.makedirs("/data/storage/probe", exist_ok=True)
sp_t, sp_meta, sp_lat, sp_gaps, sp_handles, sp_soak = {}, {}, {}, {}, [], []
sp_stamp, sp_rxst = {}, {}  # writer stamp -> listener, receipt -> writer stamp (ms)
sp_lock = threading.Lock()

def _sp_listen(name, t):
    sp_lat[name] = []
    sp_stamp[name] = []
    sp_rxst[name] = []
    sp_gaps[name] = []
    last = [None]
    def on_update(update, is_replay):
        now = time.time_ns()
        if last[0] is not None:
            sp_gaps[name].append((now - last[0]) / 1e6)
        last[0] = now
        d = update.added(cols=["receipt_timestamp", "timestamp"])
        a = d.get("receipt_timestamp")
        if a is None or len(a) == 0:
            return
        rx = a.astype("datetime64[ns]").astype(np.int64)
        st = d["timestamp"].astype("datetime64[ns]").astype(np.int64)
        m = rx > 0
        if m.any():
            with sp_lock:
                sp_lat[name].extend(((now - rx[m]) / 1e6).tolist())
                sp_stamp[name].extend(((now - st[m]) / 1e6).tolist())
                sp_rxst[name].extend(((st[m] - rx[m]) / 1e6).tolist())
    sp_handles.append(listen(t, on_update))

def _sp_make(name, fn, hops=False):
    t0 = time.time()
    t = fn()
    sp_meta[name] = {"create_s": time.time() - t0, "size_at_create": t.size}
    t1 = time.time()
    if name.startswith("tr_"):
        s = t.agg_by([agg.count_("n"), agg.sum_("v=size")])
    elif name.startswith("ob_"):
        s = t.view(["b0 = ((double[][]) bids)[0][0]"]).agg_by([agg.count_("n"), agg.max_("b0")])
    elif name.startswith("liq_"):
        s = t.agg_by([agg.count_("n"), agg.max_("m=mid")])
    else:
        s = t.agg_by([agg.count_("n"), agg.max_("m=bid")])
    s = None
    sp_meta[name]["first_full_read_s"] = time.time() - t1
    sp_meta[name]["rows_read"] = t.size
    sp_t[name] = t
    if hops:
        sp_t[name + "_hops"] = t._j_tds.attachHops()
    _sp_listen(name, t)

_sp_make("tr_tds", lambda: tds_table("trades", history_seconds=600), hops=True)
_sp_make("ob_tds", lambda: tds_table("orderbooks", history_seconds=900), hops=True)
_sp_make("bbo_tds", lambda: tds_table("bbo", history_seconds=600, symbols=BBO_SYMS), hops=True)
_sp_make("liq_tds", lambda: tds_table("perps_liquidity", history_seconds=600), hops=True)
if SP_AB:
    _sp_make("tr_clock", lambda: tds_table("trades", history_seconds=60, stream_watermark=False))
    _sp_make("ob_clock", lambda: tds_table("orderbooks", history_seconds=60, stream_watermark=False))
    _sp_make("bbo_clock", lambda: tds_table("bbo", history_seconds=60, symbols=BBO_SYMS, stream_watermark=False))
for n, tn, kw in [("tr_push", "trades", {}), ("ob_push", "orderbooks", {}), ("bbo_push", "bbo", {"symbols": BBO_SYMS}), ("liq_push", "perps_liquidity", {})]:
    t = push_table(tn, snapshot=None, capacity=20000, **kw)
    sp_t[n] = t
    _sp_listen(n, t)

_MF = jpy.get_type("java.lang.management.ManagementFactory")
def _sp_conns():
    n = 0
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            for line in open(f).read().splitlines()[1:]:
                p = line.split()
                port = int(p[2].split(":")[1], 16)
                if p[3] == "01" and port in (9000, 9010):
                    n += 1
        except OSError:
            pass
    return n
def _sp_sampler():
    while True:
        try:
            mem = _MF.getMemoryMXBean().getHeapMemoryUsage().getUsed()
            sp_soak.append({"t": time.time(), "heap_mb": mem / 1e6, "threads": _MF.getThreadMXBean().getThreadCount(),
                            "conns": _sp_conns(), "sizes": {k: v.size for k, v in sp_t.items() if not k.endswith("_hops")}})
        except Exception as e:
            sp_soak.append({"t": time.time(), "error": str(e)})
        time.sleep(30)
threading.Thread(target=_sp_sampler, daemon=True).start()
sp_started = time.time()
"""

REPORT = r"""
def _sp_pct(v):
    if not v:
        return None
    a = np.array(v)
    return {"n": len(a), "p50": float(np.percentile(a, 50)), "p90": float(np.percentile(a, 90)),
            "p99": float(np.percentile(a, 99)), "p999": float(np.percentile(a, 99.9)), "max": float(a.max())}
def _sp_gapstats(v):
    if not v:
        return None
    a = np.array(v)
    return {"n": len(a), "mean": float(a.mean()), "std": float(a.std()), "p50": float(np.percentile(a, 50)),
            "p99": float(np.percentile(a, 99)), "max": float(a.max()), "over_500ms": int((a > 500).sum())}
_rep = {"elapsed_s": time.time() - sp_started, "meta": sp_meta, "lat": {}, "gaps": {}, "stats": {}, "hops": {},
        "soak": [sp_soak[0], sp_soak[-1]] if sp_soak else [], "soak_n": len(sp_soak),
        "soak_all": sp_soak}
with sp_lock:
    for k in sp_lat:
        _rep["lat"][k] = _sp_pct(sp_lat[k])
        _rep.setdefault("lat_stamp", {})[k] = _sp_pct(sp_stamp[k])
        _rep.setdefault("rx_stamp", {})[k] = _sp_pct(sp_rxst[k])
        _rep["gaps"][k] = _sp_gapstats(sp_gaps[k])
for k, t in sp_t.items():
    if k.endswith("_hops"):
        _rep["hops"][k] = str(t.report())
    elif hasattr(t, "stats"):
        _rep["stats"][k] = t.stats()
# history page fetch while live rows arrive: a full read of every column of the trades TDS
_u = str(time.time_ns())  # unique names: Deephaven memoizes an identical agg_by on the same table
t1 = time.time()
_s = sp_t["tr_tds"].agg_by([agg.count_("n" + _u), agg.sum_("v" + _u + "=size"), agg.max_("p" + _u + "=price")])
_rep["full_read_trades_s"] = time.time() - t1
_rep["full_read_trades_rows"] = sp_t["tr_tds"].size
t1 = time.time()
_s2 = sp_t["ob_tds"].view(["b" + _u + " = ((double[][]) bids)[0][0]"]).agg_by([agg.count_("n"), agg.max_("b" + _u)])
_rep["full_read_orderbooks_s"] = time.time() - t1
_rep["full_read_orderbooks_rows"] = sp_t["ob_tds"].size
_s = _s2 = None
open("/data/storage/probe/report.json", "w").write(json.dumps(_rep, default=str))
if SP_RESET:
    with sp_lock:
        for k in sp_lat:
            sp_lat[k].clear(); sp_gaps[k].clear(); sp_stamp[k].clear(); sp_rxst[k].clear()
    for k, t in sp_t.items():
        if k.endswith("_hops"):
            t.reset()
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["start", "report"])
    ap.add_argument("--port", type=int, default=39100)
    ap.add_argument("--ab", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--data", default=None, help="host dir mounted at /data/storage")
    a = ap.parse_args()
    if a.port == 10000:
        sys.exit("refusing the live stack")
    s = Session(host="localhost", port=a.port)
    if a.cmd == "start":
        s.run_script(f"SP_AB = {a.ab}\n" + SETUP)
        print("started")
    else:
        s.run_script(f"SP_RESET = {a.reset}\n" + REPORT)
        if a.data:
            rep = json.load(open(f"{a.data}/probe/report.json"))
            rep.pop("soak_all", None)
            print(json.dumps(rep, indent=1, default=str))


if __name__ == "__main__":
    main()
