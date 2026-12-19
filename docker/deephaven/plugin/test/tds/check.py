"""Exactness smoke check of the TDS table `tds` (app tds.groovy) against QuestDB `test_tds_trades`:
closed window (everything older than SAFE seconds), keys, duplicates, sums, notional_usd == size*price,
and that the history prefix is in QuestDB's order. Run after the feed stopped:
  DH_PORT=19100 QDB_HTTP=http://localhost:19000 uv run --no-project --with pydeephaven --with pyarrow python check.py"""
import csv, io, os, sys, urllib.parse, urllib.request
from collections import Counter

from pydeephaven import Session

DH_PORT = int(os.environ.get("DH_PORT", "19100"))
QDB = os.environ.get("QDB_HTTP", "http://localhost:19000")
TABLE = os.environ.get("TDS_TABLE", "test_tds_trades")
SAFE = 5

s = Session(host="localhost", port=DH_PORT)
import pyarrow as pa

at = s.open_table("tds").to_arrow()  # the app's Groovy session has no console: convert here
ts = at.column("timestamp").cast(pa.timestamp("ns")).cast(pa.int64()).to_pylist()
t = at.to_pylist()
for r, v in zip(t, ts):
    r["ts_ns"] = v
q = (f"select cast(timestamp as long) ts_ns, exchange, symbol, trade_id, size, price, notional_usd from {TABLE} "
     f"order by timestamp, exchange, symbol, trade_id")
rows = list(csv.DictReader(io.StringIO(urllib.request.urlopen(QDB + "/exp?query=" + urllib.parse.quote(q)).read().decode())))
key = lambda r: (int(r["ts_ns"]), r["exchange"], r["symbol"], r["trade_id"])
cutoff = max(int(r["ts_ns"]) for r in rows) - SAFE * 10**9
dh = [r for r in t if r["ts_ns"] <= cutoff]
lower = min(r["ts_ns"] for r in t)  # the TDS starts at its history window
qd = [r for r in rows if lower <= int(r["ts_ns"]) <= cutoff]
dk = Counter((r["ts_ns"], r["exchange"], r["symbol"], r["trade_id"]) for r in dh)
qk = Counter(key(r) for r in qd)
bad_notional = sum(1 for r in dh if abs(r["notional_usd"] - r["size"] * r["price"]) > 1e-9 * max(1.0, abs(r["notional_usd"])))
only_dh, only_q = [k for k in dk if k not in qk], [k for k in qk if k not in dk]
dups = [k for k, c in dk.items() if c > 1]
# history prefix: the first run of rows that appear in QuestDB order
pos = 0
qlist = [key(r) for r in qd]
dlist = [(r["ts_ns"], r["exchange"], r["symbol"], r["trade_id"]) for r in dh]
n_ordered = 0
for a, b in zip(dlist, qlist):
    if a != b:
        break
    n_ordered += 1
print(f"TDS table rows={len(t)} (closed window {len(dh)}) QuestDB rows={len(rows)} (closed window {len(qd)})")
print(f"keys only in TDS={len(only_dh)} only in QuestDB={len(only_q)} duplicate keys in TDS={len(dups)} "
      f"notional!=size*price={bad_notional}")
print(f"sum(size) TDS={sum(r['size'] for r in dh):.6f} QuestDB={sum(float(r['size']) for r in qd):.6f}; "
      f"sum(notional) TDS={sum(r['notional_usd'] for r in dh):.4f} QuestDB={sum(float(r['notional_usd']) for r in qd):.4f}")
print(f"first {n_ordered} positions are in QuestDB's (timestamp, exchange, symbol, trade_id) order "
      f"(history prefix; later rows are in arrival order by design)")
exact = not only_dh and not only_q and not dups and not bad_notional and len(dh) == len(qd)
print("EXACT" if exact else "MISMATCH")
sys.exit(0 if exact else 1)
