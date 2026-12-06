"""Helpers for the cold-storage tests: SQL over HTTP, fingerprints, agent calls."""
import json, os, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__))
W = os.environ.get("TIER_TEST_DIR", "/tmp/qdb-tier-test")
A, B = 9100, 9200

def q(sql, port):
    u = f"http://127.0.0.1:{port}/exec?" + urllib.parse.urlencode({"query": sql})
    try:
        return json.load(urllib.request.urlopen(u, timeout=120))
    except urllib.error.HTTPError as e:
        return json.load(e)

def alive(port):
    try:
        return "dataset" in q("select 1", port)
    except OSError:
        return False

def x(sql, port):
    r = q(sql, port)
    if "error" in r:
        raise RuntimeError(f"{port}: {sql[:80]}: {r['error']}")
    return r.get("dataset")

def one(sql, port): return x(sql, port)[0][0]

def sh(c): return subprocess.run(c, shell=True, capture_output=True, text=True, cwd=HERE)

def start(n, http, pg, mn, ps, *env):
    r = sh(f"./start.sh {n} {http} {pg} {mn} {ps} " + " ".join(env)); assert r.returncode == 0, r.stdout + r.stderr

def stop(n): sh(f"./stop.sh {n}")

def wait_wal(port, table):
    for _ in range(300):
        r = x(f"select writerTxn, sequencerTxn from wal_tables() where name='{table}'", port)
        if r and r[0][0] >= r[0][1]: return
        time.sleep(0.1)
    raise RuntimeError(f"wal not applied {table} on {port}")

def suspended(port): return x("select name from wal_tables() where suspended", port)

def fp(port, table, where="true"):
    """row count + per-column sums + per-symbol breakdown: equal on two nodes iff the data is"""
    return x(f"select count(), sum(cast(round(px*10) as long)), sum(qty), sum(id), min(ts), max(ts), count_distinct(sym) from {table} where {where}", port)[0], \
           x(f"select sym, count(), sum(cast(round(px*10) as long)), sum(id) from {table} where {where} order by sym", port)

def parts(port, table):
    return {r[0]: r for r in x(f"select name, numRows, isParquet, diskSize, active from table_partitions('{table}') where attached", port)}

def run(port):
    for _ in range(40):  # right after a restart the agent may still be starting
        r = q("select tier_run()", port)
        if "error" not in r: return json.loads(r["dataset"][0][0])
        if "starting" not in r["error"]: raise RuntimeError(r["error"])
        time.sleep(0.5)
    raise RuntimeError("agent did not start")

def ok(c, msg):
    print(("PASS " if c else "FAIL ") + msg); sys.stdout.flush()
    if not c: raise SystemExit(1)
