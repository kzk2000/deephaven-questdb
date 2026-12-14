#!/usr/bin/env python3
"""Trade-id continuity on the e2e QuestDB (Binance aggTrade ids and Coinbase match ids are consecutive per
symbol): duplicate ids and missing ids (with the receipt times around each gap) over a window.

    python3 idgaps.py --from <epoch s> --to <epoch s> [--qdb http://127.0.0.1:39000]
    python3 idgaps.py --minutes 20

A missing id while every process stayed connected to the venue = an acknowledged row lost; gaps while
cryptofeed was down are trades nobody received. REFUSES :9000 (the live stack).
"""

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict

ap = argparse.ArgumentParser()
ap.add_argument("--qdb", default="http://127.0.0.1:39000")
ap.add_argument("--from", dest="t0", type=int)
ap.add_argument("--to", dest="t1", type=int)
ap.add_argument("--minutes", type=int, default=20)
a = ap.parse_args()
if a.qdb.rstrip("/").endswith(":9000"):
    sys.exit("refusing the live QuestDB port 9000")
t1 = a.t1 or int(time.time())
t0 = a.t0 or t1 - 60 * a.minutes


def q(s):
    url = f"{a.qdb}/exec?" + urllib.parse.urlencode({"query": s})
    return json.loads(urllib.request.urlopen(url, timeout=60).read())["dataset"]


rows = q(
    "select exchange, symbol, trade_id, receipt_timestamp from trades "
    "where exchange in ('BINANCE_FUTURES', 'COINBASE') "
    f"and timestamp >= {t0}000000::timestamp and timestamp < {t1}000000::timestamp"
)
by = defaultdict(list)
for e, s, t, rx in rows:
    try:
        by[(e, s)].append((int(t), rx))
    except (TypeError, ValueError):
        pass
for k, v in sorted(by.items()):
    v.sort()
    ids = [x[0] for x in v]
    dup = len(ids) - len(set(ids))
    gaps = [
        (v[i - 1][1][11:23], v[i][1][11:23], v[i][0] - v[i - 1][0] - 1)
        for i in range(1, len(v))
        if v[i][0] - v[i - 1][0] > 1
    ]
    print(
        f"{k[0]} {k[1]} n={len(ids)} dup_ids={dup} missing_ids={sum(g[2] for g in gaps)} "
        f"gaps(receipt before, after, n)={gaps[:6]}"
    )
