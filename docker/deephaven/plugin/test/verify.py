"""Diffs Deephaven's `trades` ring against QuestDB `trades_dh` (EXACT / MISMATCH on the last line).

Asks the test app (test/app.d/qdb_latency.groovy) to dump its table, then compares by key.
Env (defaults = the local run_dh.sh setup):
  QDB_HTTP  QuestDB REST base URL                      (http://localhost:9000)
  QDB_WORK  dir shared with the Deephaven JVM: command/dump files (`-Dqdb.work=` there; /tmp)
"""
import csv, os, time, urllib.request, urllib.parse
from collections import Counter

QDB_HTTP = os.environ.get("QDB_HTTP", "http://localhost:9000")
WORK = os.environ.get("QDB_WORK", "/tmp")
for f in (f"{WORK}/qdb_dump.done", f"{WORK}/qdb_dump.csv"):
    if os.path.exists(f): os.remove(f)
open(f"{WORK}/qdb_report.txt.cmd", "w").write("dump")
for _ in range(60):
    if os.path.exists(f"{WORK}/qdb_dump.done"): break
    time.sleep(0.5)
dh = list(csv.DictReader(open(f"{WORK}/qdb_dump.csv")))
q = "select cast(timestamp as long) ts, exchange, symbol, trade_id, size, price from trades_dh"
qt = list(csv.DictReader(urllib.request.urlopen(QDB_HTTP + "/exp?query=" + urllib.parse.quote(q)).read().decode().splitlines()))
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
