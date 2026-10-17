import csv, subprocess, time, os, urllib.request, urllib.parse
from collections import Counter
for f in ("/tmp/qdb_dump.done", "/tmp/qdb_dump.csv"):
    if os.path.exists(f): os.remove(f)
open("/tmp/qdb_report.txt.cmd", "w").write("dump")
for _ in range(60):
    if os.path.exists("/tmp/qdb_dump.done"): break
    time.sleep(0.5)
dh = list(csv.DictReader(open("/tmp/qdb_dump.csv")))
q = "select cast(timestamp as long) ts, exchange, symbol, trade_id, size, price from trades_dh"
qt = list(csv.DictReader(urllib.request.urlopen("http://localhost:9000/exp?query=" + urllib.parse.quote(q)).read().decode().splitlines()))
k = lambda r, ts: (int(r[ts]), r["exchange"], r["symbol"], r["trade_id"])
cd = Counter(k(r, "ts_nanos") for r in dh); cq = {k(r, "ts"): r for r in qt}
extra = [x for x in cd if x not in cq]; dup = [x for x, c in cd.items() if c > 1]; miss = [x for x in cq if x not in cd]
last = {}
for r in dh: last[k(r, "ts_nanos")] = (float(r["size"]), float(r["price"]))
diff = sum(1 for x, r in cq.items() if x in last and last[x] != (float(r["size"]), float(r["price"])))
print(f"deephaven rows={len(dh)} questdb rows={len(qt)} | keys only in DH={len(extra)} duplicate keys in DH={len(dup)} missing in DH={len(miss)} value mismatches={diff} ops={dict(Counter(r['qdb_op'] for r in dh))}")
for x in extra[:3]:
    print("  only-in-DH", x, "same trade_id in QuestDB:", [(r['ts'], r['exchange'], r['symbol']) for r in qt if r['trade_id'] == x[3]][:3])
for x in dup[:3]:
    print("  dup", x, [ (r['qdb_op'], r['qdb_seq_txn']) for r in dh if k(r, 'ts_nanos') == x])
print("EXACT" if not (extra or dup or miss or diff) else "MISMATCH")
