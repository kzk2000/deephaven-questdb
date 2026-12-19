#!/usr/bin/env python3
"""Print the tables of docker/e2e/latency_run.sh results:  python3 latency_report.py <res/latency/label>..."""

import json
import sys

TAB = {
    "trades": ("tr_tds", "tr_push"),
    "orderbooks": ("ob_tds", "ob_push"),
    "bbo": ("bbo_tds", "bbo_push"),
    "perps_liquidity": ("liq_tds", "liq_push"),
}


def f(p):
    return (
        "-"
        if not p
        else f"{p['p50']:.0f}/{p['p90']:.0f}/{p['p99']:.0f}/{p['p999']:.0f}/{p['max']:.0f} n={p['n']}"
    )


for d in sys.argv[1:]:
    v, p, c = (json.load(open(f"{d}/{n}.json")) for n in ("visible", "probe", "cpu"))
    print(
        f"== {d}  window {c['seconds']:.0f}s  cpu(cores) qdb {c['e2e-questdb']} dh {c['e2e-deephaven']} "
        f"ingest {c.get('e2e-ingest', c.get('e2e-cryptofeed'))}  poll {v['_poll_interval_ms']} ms"
    )
    print("   ms p50/p90/p99/p99.9/max")
    for t, (tds, push) in TAB.items():
        print(
            f" {t}\n   rx->stamp     {f(v[t]['rx_stamp'])}\n   rx->visible   {f(v[t]['rx_visible'])}"
            f" (query p50 {v[t]['query_ms_p50']:.1f} ms)\n   stamp->visible {f(v[t]['stamp_visible'])}"
        )
        for k, n in (("tds", tds), ("push", push)):
            print(
                f"   rx->{k} listener {f(p['lat'].get(n))}\n   stamp->{k} listener {f(p['lat_stamp'].get(n))}"
            )
