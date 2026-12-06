"""Ingest (in-order + late rows into remote partitions) on both nodes while the agents tier, switch and re-upload."""
import os, threading, time, random
from lib import *
for n in "abcd": sh(f"./stop.sh {n}")
sh(f"rm -rf {W}/a {W}/b {W}/c {W}/d"); sh("./s3.sh reset")
assert sh("./start.sh a 9100 8822 9103 9110").returncode == 0 and sh("./start.sh b 9200 8823 9203 9210").returncode == 0
exec(open(os.path.join(HERE, "load.py")).read())
x("ALTER TABLE trades SET STORAGE POLICY(TO PARQUET 3d, TO REMOTE 5d)", A)
base = one("select count() from trades", A)
stop = [False]; sent = [0]; late = [0]; errs = []
def ingest():
    rnd = random.Random(7); i = 0
    while not stop[0]:
        i += 1
        if i % 3 == 0:  # a late row into an old (often remote) partition
            d = rnd.randint(3, 12); ts = f"2026-10-{d:02d}T{rnd.randint(0,23):02d}:{rnd.randint(0,59):02d}:17.{i:06d}Z"; late[0] += 1
        else:
            ts = f"2026-10-18T10:{(i // 60) % 60:02d}:{i % 60:02d}.{i:06d}Z"
        sql = f"INSERT INTO trades VALUES ('{ts}', 'ZZZ', {i % 100}.5, {i}, {10**9 + i})"
        for p in (A, B):
            r = q(sql, p)
            if "error" in r: errs.append(r["error"])
        sent[0] += 1
        time.sleep(0.02)
th = threading.Thread(target=ingest); th.start()
t0 = time.time(); cycles = 0
while time.time() - t0 < 90:
    for p in (A, B):
        r = run(p)["tables"].get("trades", {}); cycles += 1
    print(f"{time.time()-t0:5.1f}s sent={sent[0]} late={late[0]} A/B last: {r}")
    time.sleep(1)
stop[0] = True; th.join()
for p in (A, B): wait_wal(p, "trades")
for _ in range(3):
    time.sleep(3); ra = run(A)["tables"]["trades"]; rb = run(B)["tables"]["trades"]
print("final A", ra); print("final B", rb)
ok(not errs, f"ingest errors: {errs[:3]}")
ok(not suspended(A) and not suspended(B), "no suspended table")
ca, cb = one("select count() from trades", A), one("select count() from trades", B)
ok(ca == cb == base + sent[0], f"row counts exact: A={ca} B={cb} expected={base + sent[0]}")
ok(fp(A, "trades") == fp(B, "trades"), "A == B (values)")
ok(rb["remote"] >= 10 and ra["remote"] >= 10, f"most old partitions remote on both after settling (A {ra['remote']}, B {rb['remote']})")
print(f"PASSED: {sent[0]} inserts ({late[0]} late into old partitions), {cycles} agent cycles")
