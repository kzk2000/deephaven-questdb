# Crossarb speed probe, exec()d in the E2E Deephaven only (never the live server), after the dashboard
# exists (Application Mode). Stamps time.time_ns() (container clock = host clock) at:
#   push  : the QuestDB push batch reaching Deephaven (Python listener on the blink push tables:
#           runs in the update cycle the plugin's requestRefresh() started) -> exch, receipt, server ts
#   engine: the crossarb tracker seeing the quote (wrapped tracker.on_quote) and emitting an episode
#   kpi   : the 5 Hz sample the "Best live net edge" tile shows (same snapshot + formulas as the
#           dashboard; text formatted like ca_kpis), the value the browser probe looks for
# Rows are buffered and appended every 2 s to /data/storage/probe/<name>.csv (e2e data copy).
import os
import threading
import time

import numpy as np
from deephaven.table_listener import listen

PROBE_DIR = "/data/storage/probe"
PROBE_SYMBOL = globals().get("PROBE_SYMBOL", "BTC")
os.makedirs(PROBE_DIR, exist_ok=True)
try:
    _pr_stop()  # noqa: F821 (previous probe run)
except NameError:
    pass

_pr_buf = {"push": [], "engine": [], "episode": [], "kpi": []}
_pr_lock = threading.Lock()
_pr_run = [True]
_pr_hdr = {
    "push": "src,exchange,symbol,exch_ns,rx_ns,ts_ns,listener_ns",
    "engine": "symbol,venue,rx_ns,engine_ns",
    "episode": "id,symbol,pair,opened,quote_rx_ns,emit_ns",
    "kpi": "sample_ns,listener_ns,text,pair,quote_rx_ns",
}
for _k, _h in _pr_hdr.items():
    with open(f"{PROBE_DIR}/{_k}.csv", "w") as _f:
        _f.write(_h + "\n")


def _pr_flush_loop():
    while _pr_run[0]:
        time.sleep(2)
        with _pr_lock:
            out = {k: v[:] for k, v in _pr_buf.items()}
            for v in _pr_buf.values():
                v.clear()
        for k, rows in out.items():
            if rows:
                with open(f"{PROBE_DIR}/{k}.csv", "a") as f:
                    f.write("".join(",".join(map(str, r)) + "\n" for r in rows))


threading.Thread(target=_pr_flush_loop, daemon=True, name="crossarb-probe-flush").start()


def _ns(a):
    return a.astype("datetime64[ns]").astype(np.int64)


def _pr_push(src):
    def on(update, is_replay):
        now = time.time_ns()
        a = update.added(
            ["exchange", "symbol", "exchange_timestamp", "receipt_timestamp", "timestamp"]
        )
        if not a or not len(a["timestamp"]):
            return
        ex, rx, ts = _ns(a["exchange_timestamp"]), _ns(a["receipt_timestamp"]), _ns(a["timestamp"])
        rows = [
            (src, e, s, int(x), int(r), int(t), now)
            for e, s, x, r, t in zip(a["exchange"], a["symbol"], ex, rx, ts)
        ]
        with _pr_lock:
            _pr_buf["push"].extend(rows)

    return on


_pr_handles = [
    listen(ca_push, _pr_push("orderbooks")),  # noqa: F821 (crossarb globals)
    listen(ca_bbo_push, _pr_push("bbo")),  # noqa: F821
]

# engine: wrap the tracker (restored by _pr_stop)
_pr_tracker = ca_engine.tracker  # noqa: F821
_pr_orig_on_quote = _pr_tracker.on_quote
_pr_orig_emit = _pr_tracker.emit
_pr_cur = [0]


def _pr_on_quote(sym, ven, bid, bsz, ask, asz, ts, now_ns):
    _pr_cur[0] = ts
    _pr_buf["engine"].append((sym, ven, int(ts), time.time_ns()))
    return _pr_orig_on_quote(sym, ven, bid, bsz, ask, asz, ts, now_ns)


def _pr_emit(ep):
    _pr_buf["episode"].append(
        (
            ep.id,
            ep.symbol,
            f"{ep.buy} > {ep.sell}",
            int(ep.end_ns is None and ep.ticks <= 1),
            _pr_cur[0],
            time.time_ns(),
        )
    )
    return _pr_orig_emit(ep)


_pr_tracker.on_quote = _pr_on_quote
_pr_tracker.emit = _pr_emit

# kpi: the dashboard's pair samples for PROBE_SYMBOL with the receipt stamps of both legs
_pr_kpi_src = (
    ca_apply(ca_samples)  # noqa: F821
    .where([f"Symbol == `{PROBE_SYMBOL}`"])
    .view(
        [
            "Pair",
            "NetBps",
            "Stale",
            "AskNs = epochNanos(AskTs)",
            "BidNs = epochNanos(BidTs)",
            "SNs = epochNanos(SampleTs)",
        ]
    )
)
_pr_last_kpi = [None]


def _pr_kpi(update, is_replay):
    now = time.time_ns()
    rows = []
    for part in (update.added(), update.modified()):
        if part:
            rows.extend(
                zip(*(part[c] for c in ("Pair", "NetBps", "Stale", "AskNs", "BidNs", "SNs")))
            )
    _pr_state.update({r[0]: r for r in rows})
    live = [r for r in _pr_state.values() if not r[2] and ca_lib.finite(r[1]) is not None]  # noqa: F821
    if not live:
        return
    best = max(live, key=lambda r: r[1])
    text = ca_lib.fmt_bps(float(best[1])) + " bp"  # noqa: F821  (as ca_kpis formats the tile)
    key = (text, best[0])
    if key != _pr_last_kpi[0]:
        _pr_last_kpi[0] = key
        _pr_buf["kpi"].append(
            (int(best[5]), now, text, str(best[0]).replace(",", ";"), int(max(best[3], best[4])))
        )


_pr_state = {}
_pr_handles.append(listen(_pr_kpi_src, _pr_kpi, do_replay=True))


def _pr_stop():
    _pr_run[0] = False
    for h in _pr_handles:
        try:
            h.stop()
        except Exception:
            pass
    _pr_tracker.on_quote = _pr_orig_on_quote
    _pr_tracker.emit = _pr_orig_emit


print(f"[crossarb probe] running for {PROBE_SYMBOL}, writing {PROBE_DIR}")
