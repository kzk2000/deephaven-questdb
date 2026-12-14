"""A push table whose QuestDB table is recreated with a retyped column: one ERROR, then it stops (no retry
loop). e2e only: python retype_check.py [--port 39100] [--qdb http://127.0.0.1:39000]"""

import argparse
import subprocess
import sys
import time
import urllib.parse
import urllib.request

from pydeephaven import Session


def sql(base, q):
    return urllib.request.urlopen(
        f"{base}/exec?" + urllib.parse.urlencode({"query": q}), timeout=30
    ).read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=39100)
    ap.add_argument("--qdb", default="http://127.0.0.1:39000")
    ap.add_argument("--container", default="e2e-deephaven")
    ap.add_argument("--tds", action="store_true", help="a Java TDS table instead of a push table")
    a = ap.parse_args()
    if a.port == 10000 or a.qdb.endswith(":9000"):
        sys.exit("refusing the live stack")
    t = "test_dh_retype"
    sql(a.qdb, f"drop table if exists {t}")
    sql(
        a.qdb,
        f"create table {t} (ts timestamp_ns, sym symbol, x long) timestamp(ts) partition by hour wal",
    )
    sql(a.qdb, f"insert into {t} values (now(), 'a', 1)")
    time.sleep(2)
    s = Session(host="localhost", port=a.port)
    if a.tds:
        s.run_script(
            f"from qdb_live import tds_table\nrt_tab = tds_table('{t}', history_seconds=600)"
        )
    else:
        s.run_script(
            f"from qdb_live import push_table\nrt_tab = push_table('{t}', snapshot='ALL', capacity=1000)"
        )
    time.sleep(3)
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1))
    sql(a.qdb, f"drop table {t}")
    sql(
        a.qdb,
        f"create table {t} (ts timestamp_ns, sym symbol, x double) timestamp(ts) partition by hour wal",
    )
    for _ in range(5):
        sql(a.qdb, f"insert into {t} values (now(), 'a', 2.5)")
        time.sleep(1)
    time.sleep(20)
    log = subprocess.run(
        ["docker", "logs", "--since", since, a.container], capture_output=True, text=True
    )
    lines = [ln for ln in (log.stdout + log.stderr).splitlines() if t in ln]
    errors = [ln for ln in lines if "ERROR" in ln]
    warns = [ln for ln in lines if "WARN" in ln]
    for ln in lines:
        print(ln[:300])
    s.run_script("rt_tab = None")
    sql(a.qdb, f"drop table if exists {t}")
    ok = len(errors) == 1 and len(warns) <= 2
    print(
        f"{'PASS' if ok else 'FAIL'} retyped column: {len(errors)} ERROR, {len(warns)} WARN lines in 25 s"
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
