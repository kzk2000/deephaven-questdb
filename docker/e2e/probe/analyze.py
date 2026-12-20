#!/usr/bin/env python3
"""Crossarb speed: hop-by-hop latency from the probe CSVs (server_probe.py) and the browser log (browser.py kpi).
    python3 analyze.py <probe dir> <browser.jsonl>
All stamps are on one clock (host = container clock; browser stamps corrected by the measured offset)."""

import bisect
import csv
import json
import sys
from collections import defaultdict


def load(path):
    with open(path) as f:
        return list(csv.DictReader(f))


def pct(v):
    v = sorted(v)
    if not v:
        return "n=0"
    q = lambda p: v[min(len(v) - 1, int(p * len(v)))]  # noqa: E731
    return f"n={len(v):>7} p50={q(0.5):8.1f} p90={q(0.9):8.1f} p99={q(0.99):8.1f} max={v[-1]:9.1f}"


def main():
    d, bfile = sys.argv[1], sys.argv[2]
    push, engine, ep, kpi = (load(f"{d}/{n}.csv") for n in ("push", "engine", "episode", "kpi"))
    ms = 1e6
    rows = []
    for src in ("orderbooks", "bbo"):
        p = [r for r in push if r["src"] == src]
        rows.append(
            (
                f"1 {src}: exchange_timestamp -> receipt (venue+network, venue clocks)",
                [(int(r["rx_ns"]) - int(r["exch_ns"])) / ms for r in p if int(r["exch_ns"]) > 0],
            )
        )
        rows.append(
            (
                f"2 {src}: receipt -> QuestDB timestamp (flush + the writer's stamp)",
                [(int(r["ts_ns"]) - int(r["rx_ns"])) / ms for r in p],
            )
        )
        rows.append(
            (
                f"3 {src}: QuestDB timestamp -> push listener in Deephaven",
                [(int(r["listener_ns"]) - int(r["ts_ns"])) / ms for r in p],
            )
        )
        rows.append(
            (
                f"  {src}: receipt -> push listener",
                [(int(r["listener_ns"]) - int(r["rx_ns"])) / ms for r in p],
            )
        )
    first_listen = {}
    for r in push:
        k = int(r["rx_ns"])
        first_listen[k] = min(first_listen.get(k, 1 << 62), int(r["listener_ns"]))
    rows.append(
        (
            "4 push listener -> crossarb tracker sees the quote",
            [
                (int(r["engine_ns"]) - first_listen[int(r["rx_ns"])]) / ms
                for r in engine
                if int(r["rx_ns"]) in first_listen
            ],
        )
    )
    rows.append(
        (
            "  receipt -> tracker sees the quote (engine)",
            [(int(r["engine_ns"]) - int(r["rx_ns"])) / ms for r in engine],
        )
    )
    opened = [r for r in ep if r["opened"] == "1" and int(r["quote_rx_ns"]) > 0]
    rows.append(
        (
            "  receipt of the triggering quote -> episode opened (emit)",
            [(int(r["emit_ns"]) - int(r["quote_rx_ns"])) / ms for r in opened],
        )
    )
    rows.append(
        (
            "5a newest leg receipt -> 5 Hz KPI sample computed (server)",
            [(int(r["listener_ns"]) - int(r["quote_rx_ns"])) / ms for r in kpi],
        )
    )
    # browser: each change of the tile -> the server KPI record with the same (text, pair) just before it
    by = defaultdict(list)
    for r in kpi:
        by[(r["text"], r["pair"].replace(";", ","))].append(
            (int(r["listener_ns"]), int(r["quote_rx_ns"]))
        )
    for v in by.values():
        v.sort()
    hop5, e2e, raf, unmatched = [], [], [], 0
    with open(bfile) as f:
        br = [json.loads(line) for line in f if line.strip()]
    for b in br:
        v = by.get((b["text"], b["pair"]))
        if not v:
            unmatched += 1
            continue
        i = bisect.bisect_right(v, (b["t_mut_ns"] + 2_000_000, 1 << 62)) - 1
        if i < 0 or b["t_mut_ns"] - v[i][0] > 5e9:
            unmatched += 1
            continue
        hop5.append((b["t_mut_ns"] - v[i][0]) / ms)
        raf.append((b["t_raf_ns"] - v[i][0]) / ms)
        e2e.append((b["t_mut_ns"] - v[i][1]) / ms)
    rows.append(("5b KPI sample (server) -> tile DOM updated in the browser", hop5))
    rows.append(("5c KPI sample (server) -> next animation frame (painted)", raf))
    rows.append(("E2E newest leg receipt -> tile updated in the browser", e2e))
    print(f"browser changes={len(br)} matched={len(hop5)} unmatched={unmatched}")
    print(f"{'hop':70s} latency ms")
    for name, v in rows:
        print(f"{name:70s} {pct(v)}")


if __name__ == "__main__":
    main()
