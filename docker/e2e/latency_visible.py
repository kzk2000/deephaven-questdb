#!/usr/bin/env python3
"""Receipt -> row readable in QuestDB, per table, on the host clock (the ingest container, QuestDB and Deephaven
share it). One thread per table polls `select receipt_timestamp, timestamp from <t> where timestamp > <last>` over REST
and stamps every new row with the time the response arrived. The rows of a thread's first answer are left out: they were
committed up to 2 s before it asked. `timestamp` is the ingest writer's commit-order stamp, so
`> last` loses no row. The first-seen time is late by the query time plus a uniform 0..interval wait: the report states
the poll interval and the median query time so the bias (~interval/2 + query/2) can be subtracted by the reader.

    python3 latency_visible.py --url http://127.0.0.1:39000 --seconds 600 --out visible.json [--interval-ms 20]
Refuses :9000 (the live stack). Prints one JSON object: per table n, rx->visible, stamp->visible, rx->stamp (ms).
"""

import argparse
import http.client
import json
import sys
import threading
import time
import urllib.parse
from urllib.parse import urlparse

import numpy as np

TABLES = ["trades", "orderbooks", "bbo", "perps_liquidity"]


def pct(v):
    if len(v) == 0:
        return None
    a = np.asarray(v)
    q = np.percentile(a, [50, 90, 99, 99.9])
    return {"n": len(a), "p50": q[0], "p90": q[1], "p99": q[2], "p999": q[3], "max": float(a.max())}


def ns(s):
    return int(np.datetime64(s[:-1], "ns").astype(np.int64)) if s else 0


def poll(host, port, table, stop, interval, out):
    conn = http.client.HTTPConnection(host, port, timeout=10)
    last, rv, sv, rs, qt = None, [], [], [], []
    while not stop.is_set():
        t0 = time.time()
        where = (
            f"where timestamp > '{last}'" if last else "where timestamp > dateadd('s', -2, now())"
        )
        q = f"select receipt_timestamp, timestamp from {table} {where} order by timestamp limit 20000"
        try:
            conn.request("GET", "/exec?" + urllib.parse.urlencode({"query": q, "nm": "true"}))
            body = conn.getresponse().read()
        except Exception:  # noqa: BLE001
            conn.close()
            conn = http.client.HTTPConnection(host, port, timeout=10)
            time.sleep(interval)
            continue
        now = time.time_ns()
        qt.append((time.time() - t0) * 1000)
        data = json.loads(body).get("dataset", [])
        for r, s in data if last else []:
            rx, st = ns(r), ns(s)
            if rx > 0:
                rv.append((now - rx) / 1e6)
                sv.append((now - st) / 1e6)
                rs.append((st - rx) / 1e6)
        if data:
            last = data[-1][1]
        time.sleep(max(0.0, interval - (time.time() - t0)))
    out[table] = {
        "rx_visible": pct(rv),
        "stamp_visible": pct(sv),
        "rx_stamp": pct(rs),
        "query_ms_p50": float(np.percentile(qt, 50)) if qt else None,
        "polls": len(qt),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--interval-ms", type=float, default=20)
    ap.add_argument("--out", default="-")
    a = ap.parse_args()
    u = urlparse(a.url)
    if u.port in (None, 9000):
        sys.exit("refusing the live stack (port 9000)")
    stop, out, th = threading.Event(), {}, []
    for t in TABLES:
        th.append(
            threading.Thread(
                target=poll, args=(u.hostname, u.port, t, stop, a.interval_ms / 1000, out)
            )
        )
        th[-1].start()
    time.sleep(a.seconds)
    stop.set()
    for t in th:
        t.join()
    out["_poll_interval_ms"] = a.interval_ms
    s = json.dumps(out, indent=1, default=float)
    print(s) if a.out == "-" else open(a.out, "w").write(s)


if __name__ == "__main__":
    main()
