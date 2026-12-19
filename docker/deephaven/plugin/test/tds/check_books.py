"""Exactness of a TDS table with DOUBLE[][] columns (test_tds_books): multiset of full rows in TDS vs QuestDB over
the closed window (everything from the TDS's first row to SAFE seconds before the newest row)."""
import json, os, urllib.parse, urllib.request
from collections import Counter

import pyarrow as pa
from pydeephaven import Session

DH_PORT = int(os.environ.get("DH_PORT", "19100"))
QDB = os.environ.get("QDB_HTTP", "http://localhost:19000")
at = Session(host="localhost", port=DH_PORT).open_table("tds").to_arrow()
print("TDS schema:", [(f.name, str(f.type)) for f in at.schema if f.name in ("bids", "asks", "timestamp")])
col = at.column("timestamp").combine_chunks()
if pa.types.is_run_end_encoded(col.type):
    col = col.view(col.type) if False else __import__("pyarrow.compute", fromlist=["x"]).run_end_decode(col)
ts = col.cast(pa.timestamp("ns")).cast(pa.int64()).to_pylist()
row = lambda t, e, s, b, a: (t, e, s, json.dumps(b), json.dumps(a))
t = [row(ts[i], r["exchange"], r["symbol"], r["bids"], r["asks"]) for i, r in enumerate(at.to_pylist())]
q = "select cast(timestamp as long) t, exchange, symbol, bids, asks from test_tds_books"
d = json.load(urllib.request.urlopen(QDB + "/exec?limit=0,1000000&query=" + urllib.parse.quote(q)))["dataset"]
qr = [row(*x) for x in d]
lo, hi = min(x[0] for x in t), max(x[0] for x in qr) - 5 * 10**9
t = [x for x in t if x[0] <= hi]; qr = [x for x in qr if lo <= x[0] <= hi]
ct, cq = Counter(t), Counter(qr)
print(f"TDS {len(t)} rows, QuestDB {len(qr)} rows in the closed window; only TDS={sum((ct-cq).values())} only QuestDB={sum((cq-ct).values())}")
print("EXACT" if ct == cq else "MISMATCH")
raise SystemExit(0 if ct == cq else 1)
