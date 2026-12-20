#!/usr/bin/env python3
"""Integration tests of the ingest writer and schema against a DISPOSABLE QuestDB.

Skipped (exit 0) unless a QuestDB address is given: `--questdb host:port` or INGEST_TEST_QUESTDB. Refuses the live
ports 9000 / 9009 / 9010 / 8812. The QuestDB must run in a docker container (`--container`) that this script may stop,
kill and start, and it must not hold data you need: the tests TRUNCATE trades.

  cargo build --release --examples          (the probe binary: target/release/examples/probe)
  docker/ingest/tests/integration.py --questdb 127.0.0.1:39400 --container rust-writer-q1 --probe <path to probe>
  optional: --fresh-questdb A: an EMPTY disposable QuestDB; the Rust init runs on A and tables(), table_columns(),
  materialized_views() are compared with golden/schema.json (--update-golden rewrites that file instead)

Guarantees checked (each is one scenario below): init idempotent; kill -9 of the writer; QuestDB stopped and started;
QuestDB killed; terminal rejection and recovery. In each: no accepted row lost, no duplicate, stamps strictly rising.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

LIVE_PORTS = {"9000", "9009", "9010", "8812"}


def sql(addr, query, timeout=30):
    url = f"http://{addr}/exec?{urllib.parse.urlencode({'query': query})}"
    with urllib.request.urlopen(url, timeout=timeout) as r:
        text = r.read().decode()
    return json.loads(text) if text.strip() else {}


def rows(addr, query):
    return sql(addr, query).get("dataset", [])


def wait_up(addr, seconds=90):
    end = time.time() + seconds
    while time.time() < end:
        try:
            sql(addr, "select 1", timeout=2)
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"QuestDB {addr} not reachable after {seconds} s")


def wait_applied(addr, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        r = rows(addr, "select writerTxn, sequencerTxn from wal_tables() where name = 'trades'")
        if r and r[0][0] == r[0][1]:
            time.sleep(0.5)
            return
        time.sleep(0.2)
    raise RuntimeError("WAL of trades not applied")


def wait_all_applied(addr, seconds=60):
    """Every WAL table applied: DDL such as ALTER ... SYMBOL CAPACITY is applied asynchronously."""
    end = time.time() + seconds
    while time.time() < end:
        r = rows(addr, "select writerTxn, sequencerTxn from wal_tables()")
        if all(a == b for a, b in r):
            return
        time.sleep(0.3)


class Env:
    def __init__(self, a):
        self.addr, self.container, self.probe = a.questdb, a.container, a.probe
        self.tmp = tempfile.mkdtemp(prefix="ingest-it-")

    def docker(self, *args):
        subprocess.run(["docker", *args], check=True, capture_output=True)

    def spool(self, name):
        path = os.path.join(self.tmp, name)
        shutil.rmtree(path, ignore_errors=True)
        return path

    def reset(self):
        sql(self.addr, "truncate table trades")

    def probe_cmd(self, mode, **kw):
        args = [self.probe, mode, f"addr={self.addr}"] + [f"{k}={v}" for k, v in kw.items()]
        return args

    def run_probe(self, mode, **kw):
        return subprocess.run(
            self.probe_cmd(mode, **kw), capture_output=True, text=True, timeout=300
        )

    def start_probe(self, mode, **kw):
        return subprocess.Popen(
            self.probe_cmd(mode, **kw), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )

    def stored(self):
        wait_applied(self.addr)
        data = rows(
            self.addr,
            "select trade_id, cast(timestamp as long) from trades where exchange = 'PROBEX' order by timestamp",
        )
        return [(int(i), ts) for i, ts in data]

    def check(self, label, lower, upper=None):
        """ids are 1..M with no hole and no duplicate, stamps strictly rise, lower <= M <= upper."""
        data = self.stored()
        ids = [i for i, _ in data]
        stamps = [t for _, t in data]
        problems = []
        if ids != list(range(1, len(ids) + 1)):
            missing = sorted(set(range(1, (max(ids) if ids else 0) + 1)) - set(ids))
            problems.append(
                f"ids not 1..{len(ids)}: missing {missing[:10]}, duplicates {len(ids) - len(set(ids))}"
            )
        if any(b <= a for a, b in zip(stamps, stamps[1:])):
            problems.append("stamps not strictly increasing")
        if len(ids) < lower:
            problems.append(f"{len(ids)} rows stored, at least {lower} were published")
        if upper is not None and len(ids) > upper:
            problems.append(f"{len(ids)} rows stored, only {upper} were sent")
        return report(label, problems, f"{len(ids)} rows")


results = []


def report(label, problems, detail=""):
    ok = not problems
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {label}  {detail}")
    for p in problems:
        print(f"      {p}")
    return ok


def read_status(path):
    try:
        sent, published, state = open(path).read().split()
        return int(sent), int(published), state
    except Exception:
        return 0, 0, "?"


def scenario_init(env):
    r = env.run_probe("init")
    first = r.stdout.strip() or r.stderr.strip()
    r2 = env.run_probe("init")
    ok = r2.returncode == 0 and "altered=[]" in r2.stdout
    report(
        "init: second run alters nothing",
        [] if ok else [f"first: {first}", f"second: {r2.stdout}{r2.stderr}"],
    )


def scenario_stats_and_books(env):
    r = env.run_probe("stats")
    got = []
    for _ in range(40):  # the insert is applied asynchronously
        got = rows(
            env.addr, "select state, detail from ingest_health where worker = 'probe-writer'"
        )
        if got:
            break
        time.sleep(0.25)
    report(
        "ingest_stats row over HTTP, visible in ingest_health",
        []
        if got == [["live", "disabled: SOME-SYMBOL refused by the venue"]]
        else [f"{r.stdout}{r.stderr} {got}"],
    )
    sql(env.addr, "truncate table orderbooks")
    r = env.run_probe("emptybook", sf=env.spool("book"))
    wait_applied(env.addr)
    n = rows(env.addr, "select count() from orderbooks where exchange = 'PROBEX'")[0][0]
    report(
        "orderbooks rows with 0 levels on one or both sides are stored",
        [] if n == 3 and "unsendable=0" in r.stdout else [f"{n} rows; {r.stdout}{r.stderr}"],
    )


def scenario_kill9(env):
    env.reset()
    sf, status = env.spool("kill9"), os.path.join(env.tmp, "status")
    p = env.start_probe("stream", sf=sf, count=4000, rate=400, status=status)
    time.sleep(4)
    _, published_before, _ = read_status(status)
    p.kill()  # SIGKILL with rows in the spool
    p.wait()
    sent, published, _ = read_status(status)
    r = env.run_probe("recover", sf=sf)
    env.check(
        "kill -9 of the writer: every published row is stored, no hole, no duplicate",
        published_before,
    )
    M = len(env.stored())
    # a new process continues numbering and its stamps stay above the old ones
    r = env.run_probe("stream", sf=sf, start=M + 1, count=500, rate=500)
    env.check("restart after kill -9: numbering continues, stamps keep rising", M + 500, M + 500)
    return r


def during_outage(env, label, hurt):
    env.reset()
    sf = env.spool(label.split()[0])
    p = env.start_probe(
        "stream", sf=sf, count=4000, rate=400, status=os.path.join(env.tmp, "status")
    )
    time.sleep(3)
    hurt()
    out, _ = p.communicate(timeout=300)
    wait_up(env.addr)
    env.run_probe("recover", sf=sf)
    env.check(f"{label}: all 4000 rows stored exactly once, stamps rising", 4000, 4000)
    if "DONE" not in out:
        report(f"{label}: probe finished", [out[-400:]])


def scenario_stop_start(env):
    def hurt():
        env.docker("stop", "-t", "2", env.container)
        time.sleep(5)
        env.docker("start", env.container)
        wait_up(env.addr)

    during_outage(env, "QuestDB stopped and started", hurt)


def scenario_kill_questdb(env):
    def hurt():
        env.docker("kill", "-s", "KILL", env.container)
        time.sleep(3)
        env.docker("start", env.container)
        wait_up(env.addr)

    during_outage(env, "QuestDB killed (SIGKILL)", hurt)


def scenario_long_outage(env):
    """QuestDB away for 90 s under load (longer than the 30 s stall rule): the sender keeps retrying, rows go
    to the spool, nothing is discarded, nothing lost."""
    env.reset()
    sf = env.spool("long")
    count = 40000  # 100 s at 400 rows/s
    p = env.start_probe(
        "stream", sf=sf, count=count, rate=400, status=os.path.join(env.tmp, "status")
    )
    time.sleep(3)
    env.docker("stop", "-t", "2", env.container)
    time.sleep(90)
    env.docker("start", env.container)
    wait_up(env.addr)
    out, _ = p.communicate(timeout=300)
    env.run_probe("recover", sf=sf)
    env.check(
        f"QuestDB away for 90 s: all {count} rows stored exactly once, stamps rising", count, count
    )
    report(
        "QuestDB away for 90 s: nothing discarded, the sender was never replaced for a stall",
        [] if "DONE" in out and "discarded=0 " in out else [f"probe said: {out[-300:]}"],
    )


def scenario_long_outage_kill9(env):
    """The same outage with kill -9 of the writer in the middle, then a restart of both: only the rows of the
    last flush window may be missing."""
    env.reset()
    sf, status = env.spool("long9"), os.path.join(env.tmp, "status")
    p = env.start_probe("stream", sf=sf, count=40000, rate=400, status=status)
    time.sleep(3)
    env.docker("stop", "-t", "2", env.container)
    time.sleep(50)  # past the 30 s stall rule
    _, published_before, _ = read_status(status)
    p.kill()
    p.wait()
    sent, _, _ = read_status(status)
    env.docker("start", env.container)
    wait_up(env.addr)
    env.run_probe("recover", sf=sf)
    # While QuestDB is down the writer thread sleeps one reconnect backoff (up to ~375 ms) per drive turn, so the rows
    # that arrive during that sleep are still in the queue when the process is killed: 400 ms of rows (160 at
    # 400 rows/s) plus the flush window and the status file's lag.
    env.check(
        "QuestDB away 50 s, writer kill -9, restart of both: published rows stored, no hole or duplicate",
        published_before,
    )
    n = len(env.stored())
    report(
        "kill -9 during the outage lost at most one reconnect backoff of rows (about 400 ms)",
        [] if sent - n <= 200 else [f"sent {sent}, stored {n}: {sent - n} missing"],
        f"{sent - n} missing",
    )


def scenario_terminal(env):
    """Retype a column under the running writer: QuestDB rejects for good; fix it and the rows arrive."""
    env.reset()
    sf = env.spool("terminal")
    p = env.start_probe(
        "stream", sf=sf, count=3000, rate=300, status=os.path.join(env.tmp, "status")
    )
    time.sleep(3)
    sql(env.addr, "alter table trades drop column size_native")
    sql(env.addr, "alter table trades add column size_native boolean")
    time.sleep(1)
    problems = []
    deadline = time.time() + 20
    state = "?"
    while time.time() < deadline:
        state = read_status(os.path.join(env.tmp, "status"))[2]
        if state == "rejected":
            break
        time.sleep(0.2)
    if state != "rejected":
        problems.append(f"writer state {state!r}, expected 'rejected' while the column is retyped")
    time.sleep(2)
    sql(env.addr, "alter table trades drop column size_native")
    sql(env.addr, "alter table trades add column size_native double")
    out, _ = p.communicate(timeout=300)
    env.run_probe("recover", sf=sf)
    env.check("terminal rejection and recovery: all 3000 rows stored exactly once", 3000, 3000)
    report(
        "terminal rejection seen and the sender replaced",
        problems
        + (
            []
            if "terminals=" in out and "terminals=0" not in out
            else [f"probe said: {out[-300:]}"]
        ),
    )


GOLDEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golden", "schema.json")
SCHEMA_TABLES = ("trades", "orderbooks", "bbo", "perps_liquidity", "ingest_stats")


def schema_snapshot(addr):
    """tables(), table_columns() of each table and materialized_views() of one QuestDB, as JSON-able lists."""
    queries = {
        "tables": "select table_name, designatedTimestamp, partitionBy, walEnabled, dedup, ttlValue, ttlUnit, matView "
        "from tables() order by table_name",
        "views": "select view_name, refresh_type, base_table_name, period_length, period_delay, view_sql "
        "from materialized_views() order by view_name",
    }
    for t in SCHEMA_TABLES:
        queries[f"columns of {t}"] = (
            f"select \"column\", type, upsertKey, symbolCapacity, symbolCached from table_columns('{t}')"
        )
    wait_all_applied(addr)
    return {name: [list(r) for r in rows(addr, q)] for name, q in queries.items()}


def schema_problems(got):
    """Differences between a schema_snapshot() and golden/schema.json, as text lines (none = equal)."""
    with open(GOLDEN) as f:
        want = json.load(f)
    problems = []
    for name in sorted(set(got) | set(want)):
        g, w = got.get(name), want.get(name)
        if g != w:
            diff = [r for r in g or [] if r not in (w or [])][:3] + [
                r for r in w or [] if r not in (g or [])
            ][:3]
            problems.append(f"{name} differ from golden/schema.json: {diff}")
    return problems


def scenario_schema_golden(a):
    """A fresh init gives the schema frozen in golden/schema.json (tables, columns, materialized views).

    --fresh-questdb must be an EMPTY disposable QuestDB. `--update-golden` writes the file instead of comparing; do that
    on purpose after a schema change and review the diff (the golden is the documented schema, see docs/architecture.md).
    """
    probe = subprocess.run(
        [a.probe, "init", f"addr={a.fresh_questdb}"], capture_output=True, text=True
    )
    if probe.returncode:
        return report("schema against the golden", [probe.stderr[-300:]])
    got = schema_snapshot(a.fresh_questdb)
    if a.update_golden:
        with open(GOLDEN, "w") as f:  # one row per line: a schema change reads as a small diff
            f.write("{\n")
            f.write(
                ",\n".join(
                    f" {json.dumps(k)}: [\n"
                    + ",\n".join("  " + json.dumps(r) for r in v)
                    + "\n ]"
                    for k, v in got.items()
                )
            )
            f.write("\n}\n")
        return report("schema golden rewritten", [])
    report(
        "schema against golden/schema.json (tables, columns, materialized views)",
        schema_problems(got),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--questdb", default=os.environ.get("INGEST_TEST_QUESTDB"))
    ap.add_argument("--container", default=os.environ.get("INGEST_TEST_CONTAINER"))
    ap.add_argument(
        "--probe", default=os.environ.get("INGEST_TEST_PROBE", "target/release/examples/probe")
    )
    ap.add_argument("--fresh-questdb", default=os.environ.get("INGEST_TEST_FRESH_QUESTDB"))
    ap.add_argument(
        "--update-golden",
        action="store_true",
        help="write golden/schema.json from the fresh QuestDB instead of comparing",
    )
    a = ap.parse_args()
    if not a.questdb:
        print("SKIPPED: no QuestDB given (--questdb host:port or INGEST_TEST_QUESTDB)")
        return 0
    for addr in (a.questdb, a.fresh_questdb):
        if addr and addr.rsplit(":", 1)[-1] in LIVE_PORTS:
            print(f"REFUSED: {addr} is a live port ({', '.join(sorted(LIVE_PORTS))})")
            return 2
    if not a.container:
        print(
            "SKIPPED: --container (the disposable QuestDB's docker name) is needed to stop and kill it"
        )
        return 0
    wait_up(a.questdb)
    env = Env(a)
    try:
        scenario_init(env)
        scenario_stats_and_books(env)
        scenario_kill9(env)
        scenario_stop_start(env)
        scenario_kill_questdb(env)
        scenario_long_outage(env)
        scenario_long_outage_kill9(env)
        scenario_terminal(env)
        if a.fresh_questdb:
            wait_up(a.fresh_questdb)
            scenario_schema_golden(a)
    finally:
        shutil.rmtree(env.tmp, ignore_errors=True)
    print(f"{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
