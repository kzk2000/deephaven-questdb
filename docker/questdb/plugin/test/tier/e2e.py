"""End-to-end: two (then three) QuestDB nodes + one S3 bucket (rclone serve s3) + a read-only FUSE mount of it."""
import os, time, glob, json, threading
from lib import *
S3DATA = f"{W}/s3data/cold/qdb"
def objects(prefix=""): return sorted(os.path.relpath(p, S3DATA) for p in glob.glob(f"{S3DATA}/{prefix}**/*.parquet", recursive=True))
def remote_dirs(node, table):
    d = [p for p in glob.glob(f"{W}/{node}/db/{table}~*") if os.path.isdir(p)][0]
    return sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob(f"{d}/*/data.parquet") if os.path.islink(p))
def wait_parquet(port, table, n, t=60):
    for _ in range(t * 2):
        if one(f"select count() from table_partitions('{table}') where isParquet", port) >= n: return True
        time.sleep(0.5)
    return False
def run_until(port, table, key, want, tries=6):
    r = None
    for _ in range(tries):
        r = run(port)["tables"].get(table, {})
        if r.get(key, 0) >= want: return r
        time.sleep(2.5)
    return r

t0 = time.time()
for n in "abcd": stop(n)
sh(f"rm -rf {W}/a {W}/b {W}/c {W}/d"); print(sh("./s3.sh reset").stdout.strip())
start("a", 9100, 8822, 9103, 9110); start("b", 9200, 8823, 9203, 9210)
exec(open(os.path.join(HERE, "load.py")).read())
base = {t: fp(A, t) for t in ("trades", "skew")}
ok(base["trades"] == fp(B, "trades") and base["skew"] == fp(B, "skew"), "both nodes loaded identically")

print("--- policy: Enterprise syntax, shared through the bucket")
x("ALTER TABLE trades SET STORAGE POLICY(TO PARQUET 3d, TO REMOTE 5d, DROP REMOTE 30d)", A)
x("ALTER TABLE skew SET STORAGE POLICY(TO REMOTE 5 DAYS)", A)
sp = {r[0]: r for r in x("select table_name, enabled, to_parquet, to_remote, drop_remote from storage_policies()", A)}
ok(sp["trades"][2:] == ["3 DAYS", "5 DAYS", "30 DAYS"] and sp["skew"][2:] == ["5 DAYS", "5 DAYS", None], f"storage_policies() shows remote stages {sp}")
ok("STORAGE POLICY(TO PARQUET 3 DAYS, TO REMOTE 5 DAYS, DROP REMOTE 30 DAYS)" in one("show create table trades", A), "SHOW CREATE TABLE round-trips")
for bad, msg in [("(TO REMOTE 5d, DROP REMOTE 2d)", "after TO REMOTE"), ("(DROP REMOTE 9d)", "needs TO REMOTE"),
                 ("(TO PARQUET 6d, TO REMOTE 5d)", "before TO PARQUET"), ("(DROP LOCAL 5d)", "implied")]:
    r = q(f"ALTER TABLE trades SET STORAGE POLICY{bad}", A); ok(msg in r.get("error", ""), f"rejected {bad}: {r.get('error')}")
ok(wait_parquet(A, "trades", 15), "0009 job converts TO PARQUET on A (15 partitions)")
ok(wait_parquet(A, "skew", 13), "TO REMOTE alone implies conversion at 5d (13 skew partitions)")

print("--- leader uploads, every node adopts")
time.sleep(2.5)
r = run_until(A, "trades", "remote", 13); print(r)
ok(r["remote"] == 13 and one("select tier_status()", A).find('"leader":true') > 0, "A is leader, 13 trades partitions remote")
ok(fp(A, "trades") == base["trades"], "A trades exact")
total = one("select count() from trades", B); short = []; nq = [0]; stopq = [False]
def reader():
    while not stopq[0]:
        c = one("select count() from trades", B); nq[0] += 1
        if c != total: short.append(c)
th = threading.Thread(target=reader); th.start()
r = run(B); stopq[0] = True; th.join(); print(r["tables"])
ok(nq[0] > 20 and not short, f"no query saw a partition missing while B switched partitions ({nq[0]} concurrent queries)")
# B's own storage-policy job converts the same partitions meanwhile; one that changes under the
# adoption is retried next cycle
adopted = r["tables"]["trades"]["adopted"] + (run_until(B, "trades", "remote", 13)["adopted"] if r["tables"]["trades"]["remote"] < 13 else 0)
ok(one("select to_remote from storage_policies() where table_name='trades'", B) == "5 DAYS", "B received the policy from the bucket")
ok(one("select count() from table_partitions('trades') where isRemotelyServed", B) == 13, "table_partitions() shows 13 isRemotelyServed")
rd = q("ALTER TABLE trades DETACH PARTITION LIST '2026-10-03'", B); time.sleep(1)
ok(not suspended(B) and "2026-10-03" in parts(B, "trades"), f"DETACH of a remote partition refused, table not suspended {rd}")
ok(adopted == 13 and len(remote_dirs("b", "trades")) == 13, "B adopted 13 trades partitions (from native, no conversion needed)")
ok(fp(B, "trades") == base["trades"], "B trades exact")
time.sleep(2.5); run_until(A, "skew", "remote", 13)
r = run(B)["tables"]["skew"]; print(r)
ok(r["failed"] == 13 and r["adopted"] == 0, "B refuses skew: its symbol tables differ from the uploader's (checked before switching)")
ok(fp(B, "skew") == base["skew"] and fp(A, "skew") == base["skew"], "skew exact on both (B keeps its local copy)")
ok(not suspended(A) and not suspended(B), "no suspended tables")
ok(sum(os.path.getsize(p) for p in glob.glob(f"{W}/b/db/trades~*/2026-10-0[1-9]*/*") if not os.path.islink(p)) < 20000, "B keeps ~600 bytes per remote partition")

print("--- late data into a remote partition")
for p in (A, B):
    x("INSERT INTO trades VALUES ('2026-10-05T12:00:30Z', 'EEE', 1.5, 7, 999)", p); wait_wal(p, "trades")
ok(not suspended(A) and not suspended(B), "late row into a multi-row-group remote partition: no in-place write to the read-only file")
late = fp(A, "trades"); ok(late == fp(B, "trades") and late != base["trades"], "late row visible on both (partition rehydrated locally)")
old = [o for o in objects("trades/2026-10-05/")]
time.sleep(2.5); r = run(A)["tables"]["trades"]; ok(r["uploaded"] == 1, f"leader re-uploaded the changed partition {r}")
r = run(B)["tables"]["trades"]; ok(r["adopted"] == 1 and fp(B, "trades") == late, "B adopted the new version, exact")
time.sleep(6); run(B); run(A)
ok(not any(o in objects() for o in old) and len(objects("trades/2026-10-05/")) == 1, "GC removed the old object after the grace period")

print("--- schema change: ADD COLUMN, then a late row into a remote partition")
for p in (A, B):
    x("ALTER TABLE trades ADD COLUMN venue SYMBOL", p); wait_wal(p, "trades")
    x("INSERT INTO trades (ts, sym, px, qty, id, venue) VALUES ('2026-10-06T08:00:30Z', 'EEE', 2.5, 8, 1000, 'X1')", p); wait_wal(p, "trades")
late = fp(A, "trades"); time.sleep(2.5)
r = run(A)["tables"]["trades"]; ok(r["uploaded"] == 1, "leader uploaded the partition with the new column")
r = run(B)["tables"]["trades"]; ok(r["adopted"] == 1 and r["failed"] == 0 and fp(B, "trades") == late, "B adopted it: added columns keep the layout compatible, exact")
ok(one("select count() from trades where venue = 'X1'", B) == 1 and one("select count() from trades where venue is null", B) == one("select count() from trades", B) - 1, "new column reads back (value + column tops) on B")

print("--- rehydrate / release")
print(one("select tier_rehydrate('trades', '2026-10-04')", B))
ok("2026-10-04" not in " ".join(remote_dirs("b", "trades")) and fp(B, "trades") == late, "rehydrated: local copy, exact")
run(B); ok(not any(d.startswith("2026-10-04") for d in remote_dirs("b", "trades")), "pinned: not re-adopted")
one("select tier_release('trades', '2026-10-04')", B); run(B)
ok(any(d.startswith("2026-10-04") for d in remote_dirs("b", "trades")) and fp(B, "trades") == late, "released: remote again, exact")

print("--- object store outage")
sh("./s3.sh stop")
ok(fp(A, "trades") == late and fp(B, "trades") == late, "S3 down: remote partitions still served (mount cache), exact")
r = run(A); ok(r["leader"] is False, "S3 down: agent steps down, touches nothing")
ok(fp(A, "trades") == late and not suspended(A), "S3 down: no damage")
sh("./s3.sh start")
ok(run(A)["leader"] is True, "S3 back: leader again")

print("--- leader failover, policy change on the new leader")
stop("a"); time.sleep(31)
r = run(B); ok(r["leader"] is True, "B took the lease after A's expired")
x("ALTER TABLE trades SET STORAGE POLICY(TO PARQUET 3d, TO REMOTE 3d, DROP REMOTE 16d)", B)
ok(wait_parquet(B, "trades", 13), "B's own 0009 job converted (policy synced earlier)")
time.sleep(3); r = run(B)["tables"]["trades"]; print(r)
r = run_until(B, "trades", "remote", 13); print(r)
parts_b = parts(B, "trades")
ok("2026-10-01" not in parts_b and "2026-10-02" not in parts_b, "DROP REMOTE 16d dropped 10-01, 10-02 on B")
ok(r["remote"] == 13, "B uploaded 10-14, 10-15 as new leader (13 remote: 10-03..10-15)")
start("a", 9100, 8822, 9103, 9110)
r = run(A); print(r["tables"]["trades"])
ok(r["leader"] is False and one("select to_remote from storage_policies() where table_name='trades'", A) == "3 DAYS", "A rejoined as follower with B's policy")
fa, fb = fp(A, "trades"), fp(B, "trades")
if fa != fb:
    print(fa, fb, sep="\n"); pa, pb = parts(A, "trades"), parts(B, "trades")
    for k in sorted(set(pa) | set(pb)): print(k, pa.get(k), pb.get(k))
    print(x("select ts, tbl, part, action, detail from tier_log order by ts desc limit 15", A))
ok(fa == fb, "A == B after rejoin")
ok("2026-10-01" not in parts(A, "trades") and len(remote_dirs("a", "trades")) == 13, "A dropped 10-01/02 and adopted B's uploads")
time.sleep(6); run(A); run(B)
ok(not objects("trades/2026-10-01/") and not objects("trades/2026-10-02/"), "GC removed dropped partitions' objects")

print("--- a failed read-back rolls back to the local copy")
stop("a")
x(DDL.format(t="rb"), B)
for d in range(1, 19): ins("rb", d, B, 300)
start("a", 9100, 8822, 9103, 9110, "QDB_TIER_TEST_FAIL_VERIFY=2026-10-05", "QDB_TIER_TEST_CRASH_AFTER_SWITCH=2026-10-08")
x(DDL.format(t="rb"), A)
for d in range(1, 19): ins("rb", d, A, 300)
wait_wal(A, "rb"); wait_wal(B, "rb"); rb = fp(A, "rb"); ok(rb == fp(B, "rb"), "rb loaded on both")
x("ALTER TABLE rb SET STORAGE POLICY(TO PARQUET 3d, TO REMOTE 5d)", B)
wait_parquet(B, "rb", 15); time.sleep(2.5); r = run_until(B, "rb", "remote", 13); ok(r["remote"] == 13, f"B uploaded rb {r}")
try: run(A)
except Exception: pass
time.sleep(1); ok(not alive(A), "A crashed right after switching 2026-10-08, before verifying it")
pend = json.load(open(f"{W}/a/.tier/pending.json")); ok(any(k.endswith("/2026-10-08") for k in pend), f"the switch is recorded as pending {list(pend)}")
stop("a"); start("a", 9100, 8822, 9103, 9110)
r = run(A)["tables"]["rb"]; print(r)
ok(r["remote"] == 12 and r["failed"] == 1, "after restart: 10-08 verified and kept, 12 remote, the failed one still refused")
ok(fp(A, "rb") == rb and not suspended(A), "A rb exact after the rollback, not suspended")
ok(not one("select isRemotelyServed from table_partitions('rb') where name = '2026-10-05'", A) and "2026-10-05" not in " ".join(remote_dirs("a", "rb")),
   "rolled-back partition is local again")
ok(not glob.glob(f"{W}/a/.tier/backup/*/*") and json.load(open(f"{W}/a/.tier/pending.json")) == {}, "no backups or pending adoptions left")

print("--- mount gone: queries fail cleanly, the node stays up")
stop("a"); sh("./s3.sh unmount"); start("a", 9100, 8822, 9103, 9110)
r = q("select sum(qty) from trades", A)
ok("not readable" in r.get("error", "") and q("select 1", A).get("dataset") == [[1]], f"query on remote partitions errors, no crash: {r.get('error', '')[:90]}")
sh("./s3.sh mount"); time.sleep(1)
ok(fp(A, "trades") == fp(B, "trades"), "mount back: same query exact, without a restart")

print("--- snapshot + bootstrap a new node")
print(one("select tier_snapshot()", A))  # A reads every remote partition (failed=0): its symbol tables match the bucket
start("c", 9300, 8824, 9303, 9310, "QDB_TIER_BOOTSTRAP=true", "QDB_TIER_ROLE=follower")
time.sleep(2)
ok(fp(9300, "trades") == fp(A, "trades") and fp(9300, "skew") == fp(A, "skew"), "C bootstrapped from the snapshot: exact")
ok(len(remote_dirs("c", "trades")) == 13, "C serves the remote partitions from the bucket (symlinks in the snapshot)")
r = run(9300)["tables"]; print(r.get("skew"))
ok(r["skew"]["remote"] == 13 and r["skew"]["failed"] == 0, "C adopts skew too: same symbol tables as the snapshot source")
ok(fp(9300, "skew") == base["skew"], "C skew exact")

print("--- guard: remote stages need cold storage")
start("d", 9400, 8825, 9403, 9410, "QDB_TIER_ENABLED=false")
x("CREATE TABLE g (ts TIMESTAMP, v LONG) TIMESTAMP(ts) PARTITION BY DAY WAL", 9400)
r = q("ALTER TABLE g SET STORAGE POLICY(TO PARQUET 1d, TO REMOTE 2d)", 9400); ok("needs cold storage" in r.get("error", ""), f"rejected without tier: {r.get('error')}")
ok("error" not in q("ALTER TABLE g SET STORAGE POLICY(TO PARQUET 1d)", 9400), "TO PARQUET alone still fine")
stop("d")
print("event log B:", x("select action, count() from tier_log group by action order by 1", B))
print(f"ALL PASSED in {time.time() - t0:.0f}s")
