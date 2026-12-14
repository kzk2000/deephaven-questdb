"""Regression: QuestDB's TTL drops a partition under rows a Java TDS table already published.

Throwaway table `test_tds_ttl` (TTL 1 HOURS, created and dropped here): 100 rows two hours back are published,
one current row makes QuestDB drop their partition. Checks: `missing_rows` counts each row once (100, not
double), the table keeps working (size 101, no failure), the dropped rows read as null rows, a null-safe
orderbooks_live-style view opens, and the unguarded `bids[0][0]` form is the one that throws (why the
notebook guards it). Run against a Deephaven with the tds jar whose QuestDB host is the same server:

    DH_PORT=39100 QDB_HTTP=http://127.0.0.1:39000 uv run --no-project --with pydeephaven --with pyarrow python ttl_drop.py
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from pydeephaven import Session

QDB = os.environ.get("QDB_HTTP", "http://localhost:9000")
DH_PORT = int(os.environ.get("DH_PORT", "10000"))
# refuse the stack's default (live) ports: see docker/questdb/plugin/test/_qdb.py
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "questdb/plugin/test"))
from _qdb import require_disposable  # noqa: E402

require_disposable(QDB, DH_PORT)
T = "test_tds_ttl"


def q(s):
    d = json.load(
        urllib.request.urlopen(QDB + "/exec?" + urllib.parse.urlencode({"query": s}), timeout=30)
    )
    if "error" in d:
        raise RuntimeError(f"{s}: {d['error']}")
    return d.get("dataset")


ok_all = True


def ok(cond, what):
    global ok_all
    ok_all &= bool(cond)
    print(("PASS  " if cond else "FAIL  ") + what)


q(f"drop table if exists {T}")
q(
    f"create table {T} (timestamp timestamp_ns, exchange symbol, bids double[][], receipt_timestamp timestamp_ns) "
    "timestamp(timestamp) partition by hour ttl 1 hours wal"
)
old = int(time.time()) // 3600 * 3600 - 2 * 3600 + 60
q(
    f"insert into {T} select cast(({old} + x) * 1000000000L as timestamp_ns), 'X', ARRAY[[1.0 + x, 2.0], [3.0, 4.0]], "
    f"cast(({old} + x) * 1000000000L as timestamp_ns) from long_sequence(100)"
)
for _ in range(20):
    if q(f"select count() from {T}")[0][0] == 100:
        break
    time.sleep(0.5)
s = Session(host="localhost", port=DH_PORT)
s.run_script(f"""
import json
from deephaven import agg, new_table
from deephaven.column import string_col
from qdb_live import tds_table
tt_raw = tds_table("{T}", history_seconds=None)
def _tt_stats():
    return new_table([string_col("v", [json.dumps(tt_raw.stats())])])
""")
time.sleep(2)
s.run_script("tt_c0 = tt_raw.view(['b = bids[0][0]']).agg_by([agg.count_('n'), agg.sum_('b')])")
ok(
    s.open_table("tt_c0").to_arrow().to_pylist() == [{"n": 100, "b": 5150.0}],
    "100 published rows read before the drop",
)
q(f"insert into {T} select now(), 'X', ARRAY[[9.0, 2.0], [3.0, 4.0]], now() from long_sequence(1)")
for _ in range(40):
    time.sleep(0.5)
    if q(f"select count() from {T}")[0][0] == 1:
        break
ok(q(f"select count() from {T}")[0][0] == 1, "QuestDB dropped the old partition by TTL")
time.sleep(2)
s.run_script(
    "tt_safe = tt_raw.view(['timestamp', 'best_bid = bids == null ? NULL_DOUBLE : bids[0][0]', "
    "'bid_prices = bids == null ? null : bids[0]']).select()"
)
a = s.open_table("tt_safe").to_arrow()
bb = a.column("best_bid").to_pylist()
ok(
    len(bb) == 101 and sum(x is None for x in bb) == 100 and bb[-1] == 9.0,
    f"null-safe view opens: {len(bb)} rows, {sum(x is None for x in bb)} null rows, newest best_bid {bb[-1]}",
)
try:
    s.run_script("tt_bad = tt_raw.view(['best_bid = bids[0][0]']).select()")
    ok(False, "unguarded bids[0][0] over the dropped rows unexpectedly worked")
except Exception as e:  # noqa: BLE001
    ok(
        "NullPointerException" in str(e),
        "unguarded bids[0][0] throws NullPointerException (why formulas must be null-safe)",
    )
s.run_script("tt_s = _tt_stats()")
st = json.loads(s.open_table("tt_s").to_arrow().column("v")[0].as_py())
ok(
    st["size"] == 101 and st["failure"] is None,
    f"table keeps working (size {st['size']}, failure {st['failure']})",
)
ok(st["missing_rows"] == 100, f"missing_rows counts each dropped row once ({st['missing_rows']})")
s.run_script("tt_raw._j_tds.close()\ntt_raw = tt_c0 = tt_safe = tt_s = None")
q(f"drop table {T}")
print("PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
