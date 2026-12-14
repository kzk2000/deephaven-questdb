#!/bin/bash
# Functional checks of the storage-policy patch against a running QuestDB (creates and drops t_* tables).
#   QDB_URL=http://localhost:9000 docker/questdb/questdb-patches/test/storage_policy.sh
# The server must check often: QDB_STORAGE_POLICY_CHECK_INTERVAL=5000, QDB_STORAGE_POLICY_RETRY_INTERVAL=1000
# (e.g. in docker-compose.yml's questdb environment). With qdb.acl on, set QDB_TOKEN to an admin token.
URL=${QDB_URL:-http://localhost:9000}
AUTH=(); [ -n "${QDB_TOKEN:-}" ] && AUTH=(-H "Authorization: Bearer $QDB_TOKEN")
Q() { curl -sG "${AUTH[@]}" "$URL/exec" --data-urlencode "query=$1" | python3 -c '
import json,sys
d=json.load(sys.stdin)
if "error" in d: print("ERROR:", d["error"], "@", d.get("position")); sys.exit()
if "dataset" not in d: print(d); sys.exit()
print(" | ".join(c["name"] for c in d["columns"]))
for r in d["dataset"]: print(" | ".join(str(x) for x in r))'; }
PASS=0; FAIL=0
ok() { echo "PASS  $1"; PASS=$((PASS+1)); }
ko() { echo "FAIL  $1 :: $2"; FAIL=$((FAIL+1)); }
val() { Q "$1" | tail -1; }
expect() { local got; got=$(val "$2"); [ "$got" == "$3" ] && ok "$1" || ko "$1" "got [$got] want [$3]"; }
# like expect, but polls up to 10 s (status counters for WAL tables lag the conversion by one job pass)
expect_soon() { local got; for _ in $(seq 20); do got=$(val "$2"); [ "$got" == "$3" ] && break; sleep 0.5; done
  [ "$got" == "$3" ] && ok "$1" || ko "$1" "got [$got] want [$3]"; }
expect_err() { local got; got=$(Q "$2"); echo "$got" | grep -q "ERROR: .*$3" && ok "$1" || ko "$1" "$got"; }
wait_parquet() { # table, expected parquet partition count, timeout s
  for _ in $(seq 1 $3); do [ "$(val "select count() from table_partitions('$1') where isParquet")" == "$2" ] && return 0; sleep 1; done; return 1; }
csv() { curl -sG "${AUTH[@]}" "$URL/exp" --data-urlencode "query=select * from $1 order by ts, k" | sha256sum | cut -c1-16; }

for t in t_wal t_nonwal t_ctas t_ren t_ren2 t_drop t_dis t_types; do Q "drop table if exists $t" >/dev/null; done
Q "drop materialized view if exists mv1" >/dev/null

# --- syntax
Q "create table t_wal (ts timestamp, k long, v double) timestamp(ts) partition by day ttl 1 year storage policy(to parquet 2 days) wal" >/dev/null
expect "CREATE with TTL + STORAGE POLICY" "select to_parquet from storage_policies() where table_name='t_wal'" "2 DAYS"
Q "show create table t_wal" | grep -q "TTL 1 YEAR STORAGE POLICY(TO PARQUET 2 DAYS)" && ok "SHOW CREATE TABLE round-trips the policy" || ko "SHOW CREATE TABLE" "$(Q "show create table t_wal")"
expect_err "TO REMOTE rejected without cold storage" "alter table t_wal set storage policy(to parquet 1d, to remote 3d)" "needs cold storage"
expect_err "DROP LOCAL rejected" "alter table t_wal set storage policy(drop local 3d)" "DROP LOCAL is implied"
expect_err "zero interval rejected" "alter table t_wal set storage policy(to parquet 0d)" "must be positive"
expect_err "sub-partition granularity rejected" "alter table t_wal set storage policy(to parquet 5h)" "multiple of the partition size"
expect_err "duplicate stage rejected" "alter table t_wal set storage policy(to parquet 2d, to parquet 3d)" "duplicate"
expect_err "missing parenthesis" "alter table t_wal set storage policy to parquet 2d" "expected"
expect_err "trailing garbage" "alter table t_wal set storage policy(to parquet 2d) x" "unexpected token"
expect_err "non-partitioned table" "create table t_np (ts timestamp) timestamp(ts) partition by none storage policy(to parquet 1d)" "partitioned table"

# --- conversion, WAL
Q "insert into t_wal select ('2026-10-01'::timestamp + x*60000000)::timestamp, x, rnd_double() from long_sequence(20000)" >/dev/null
sleep 2; before=$(csv t_wal)
# max ts 2026-10-14T21:20 -> partitions whose start is older than 10-12T21:20 convert: 10-01..10-12 = 12
wait_parquet t_wal 12 30 && ok "WAL table converts aged partitions" || ko "WAL convert" "$(Q "select name,isParquet from table_partitions('t_wal')")"
expect "active and young partitions stay native" "select count() from table_partitions('t_wal') where not isParquet" "2"
[ "$(csv t_wal)" == "$before" ] && ok "WAL data identical after conversion" || ko "WAL data identical" "checksum differs"
expect_soon "status counts conversions" "select converted_partitions from storage_policies() where table_name='t_wal'" "12"

# --- later data ages more partitions over time
Q "insert into t_wal select ('2026-10-14T22:00'::timestamp + x*60000000)::timestamp, 100000 + x, rnd_double() from long_sequence(1500)" >/dev/null
wait_parquet t_wal 13 30 && ok "new data makes the next partition eligible" || ko "aging" "$(Q "select name,isParquet from table_partitions('t_wal')")"

# --- late O3 rows into a converted partition
Q "insert into t_wal values ('2026-10-03T12:00:30', -1, 1.5)" >/dev/null; sleep 2
expect "late row lands in parquet partition" "select count() from t_wal where k = -1" "1"
expect "partition still parquet after late row" "select isParquet from table_partitions('t_wal') where name='2026-10-03'" "True"

# --- DISABLE / ENABLE
Q "create table t_dis (ts timestamp, k long) timestamp(ts) partition by day wal" >/dev/null
expect_err "ENABLE without policy" "alter table t_dis enable storage policy" "no storage policy"
Q "alter table t_dis set storage policy(to parquet 1 day)" >/dev/null
Q "alter table t_dis disable storage policy" >/dev/null
Q "insert into t_dis select ('2026-10-01'::timestamp + x*3600000000)::timestamp, x from long_sequence(200)" >/dev/null
sleep 8
expect "DISABLE stops conversion" "select count() from table_partitions('t_dis') where isParquet" "0"
expect "storage_policies shows disabled" "select enabled from storage_policies() where table_name='t_dis'" "False"
Q "alter table t_dis enable storage policy" >/dev/null
wait_parquet t_dis 8 30 && ok "ENABLE resumes conversion" || ko "ENABLE" "$(Q "select name,isParquet from table_partitions('t_dis')")"
Q "alter table t_dis drop storage policy" >/dev/null
expect "DROP removes policy" "select count() from storage_policies() where table_name='t_dis'" "0"
expect_err "DROP twice" "alter table t_dis drop storage policy" "no storage policy"

# --- non-WAL
Q "create table t_nonwal (ts timestamp, k long, s symbol, v varchar) timestamp(ts) partition by day bypass wal storage policy(to parquet 1 day)" >/dev/null
Q "insert into t_nonwal select ('2026-10-01'::timestamp + x*3600000000)::timestamp, x, rnd_symbol('a','b'), rnd_varchar(1,10,1) from long_sequence(200)" >/dev/null
before=$(csv t_nonwal)
wait_parquet t_nonwal 8 30 && ok "non-WAL table converts" || ko "non-WAL" "$(Q "select name,isParquet from table_partitions('t_nonwal')")"
[ "$(csv t_nonwal)" == "$before" ] && ok "non-WAL data identical" || ko "non-WAL data" "checksum differs"

# --- CTAS
expect_err "duplicate STORAGE POLICY clause" "create table t_dup (ts timestamp) timestamp(ts) partition by day storage policy(to parquet 1d) wal storage policy(to parquet 2d)" "duplicate"
Q "create table t_ctas as (select * from t_wal where k < 5000) timestamp(ts) partition by day storage policy(to parquet 1 day) wal" >/dev/null
wait_parquet t_ctas 3 30 && ok "CREATE TABLE AS SELECT with policy" || ko "CTAS" "$(Q "select name,isParquet from table_partitions('t_ctas')")"

# --- rename keeps the policy, drop removes it
Q "create table t_ren (ts timestamp, k long) timestamp(ts) partition by day storage policy(to parquet 1 day) wal" >/dev/null
Q "rename table t_ren to t_ren2" >/dev/null; sleep 1
expect "policy follows RENAME" "select to_parquet from storage_policies() where table_name='t_ren2'" "1 DAY"
Q "insert into t_ren2 select ('2026-10-01'::timestamp + x*3600000000)::timestamp, x from long_sequence(100)" >/dev/null
wait_parquet t_ren2 4 30 && ok "renamed table converts" || ko "renamed" "$(Q "select name,isParquet from table_partitions('t_ren2')")"
Q "drop table t_ren2" >/dev/null; sleep 1
expect "DROP TABLE removes policy" "select count() from storage_policies() where table_name='t_ren2'" "0"

# --- N MINUTES partitions (QuestDB >= 10.3.0): policy and TTL units stay HOUR and up
Q "drop table if exists t_min" >/dev/null; Q "drop table if exists t_minttl" >/dev/null
expect_err "minute unit rejected in a policy" "create table t_min (ts timestamp, k long) timestamp(ts) partition by 5 minutes storage policy(to parquet 15 minutes) wal" "invalid unit"
Q "create table t_min (ts timestamp, k long, v double) timestamp(ts) partition by 5 minutes storage policy(to parquet 1 hour) wal" >/dev/null
Q "insert into t_min select ('2026-10-01'::timestamp + x*1000000)::timestamp, x, rnd_double() from long_sequence(10800)" >/dev/null
sleep 2; before=$(csv t_min)
# 3 h of 1 row/s, max ts 03:00:00: the 24 partitions 00:00..01:55 end before max - 1 h, 02:00 at it
wait_parquet t_min 25 30 && ok "5 MINUTES table converts aged partitions" || ko "5 MINUTES convert" "$(Q "select name,isParquet from table_partitions('t_min')")"
[ "$(csv t_min)" == "$before" ] && ok "5 MINUTES data identical after conversion" || ko "5 MINUTES data identical" "checksum differs"
Q "create table t_minttl (ts timestamp, k long, v double) timestamp(ts) partition by 5 minutes ttl 1 hour wal" >/dev/null
Q "insert into t_minttl select ('2026-10-01'::timestamp + x*1000000)::timestamp, x, rnd_double() from long_sequence(10800)" >/dev/null
expect_soon "TTL 1 HOUR on 5 MINUTES keeps 12 partitions + the active one" "select count() from table_partitions('t_minttl')" "13"
expect "TTL 1 HOUR on 5 MINUTES: oldest row kept" "select min(ts) from t_minttl" "2026-10-01T02:00:00.000000Z"
Q "drop table t_min" >/dev/null; Q "drop table t_minttl" >/dev/null

# --- mat views
Q "create materialized view mv1 as (select ts, count() c from t_wal sample by 1h) partition by day" >/dev/null
expect_err "materialized view rejected" "create materialized view mv2 as (select ts, count() c from t_wal sample by 1h) partition by day storage policy(to parquet 1d)" "materialized views"
Q "drop materialized view if exists mv1" >/dev/null

echo "passed=$PASS failed=$FAIL"
test "$FAIL" -eq 0
