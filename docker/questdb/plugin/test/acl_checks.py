"""
Access-control checks of the qdb.acl plugin that need only QuestDB (no portal / IdP): HS256 JWTs,
grants file (table, column-limited, insert, admin, `*`), REST /exec, ILP over HTTP, the pub/sub
port (401 without credentials, SUBSCRIBE needs every column, HISTOGRAM any), revoke mid-stream
(grants file hot reload, stream ends within the 5 s recheck), expired / forged tokens.

Start a disposable server with access control, e.g.
    mkdir -p /tmp/acl && : > /tmp/acl/acl.conf && chmod 666 /tmp/acl/acl.conf
    docker run -d --rm --name qdb-acl-test -p 127.0.0.1:19600:9000 -p 127.0.0.1:19610:9010 \\
      -v /tmp/acl:/acl -e QDB_ACL_JWT_HS256_SECRET=acl-test-secret-0123456789abcdef \\
      -e QDB_ACL_GRANTS_FILE=/acl/acl.conf -e QDB_HTTP_USER=admin -e QDB_HTTP_PASSWORD=quest \\
      questdb-pubsub:<tag>
then
    QDB_HTTP=http://127.0.0.1:19600 QDB_PUBSUB=127.0.0.1:19610 ACL_FILE=/tmp/acl/acl.conf \\
      ACL_SECRET=acl-test-secret-0123456789abcdef python3 acl_checks.py

Admin password for REST/ILP checks: QDB_ADMIN_PASSWORD (default `quest`, as QDB_HTTP_PASSWORD above).
Optional QDB_ILP_PORT (the host port mapped to 9009) adds the anonymous ILP/TCP write check.
Never point it at a production server (it rewrites the grants file). Requires questdb and pyarrow.
"""

import base64
import hashlib
import hmac
import json
import os
import queue
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import questdb

HTTP = os.environ.get("QDB_HTTP", "http://127.0.0.1:19600")
PUBSUB = os.environ.get("QDB_PUBSUB", "127.0.0.1:19610")
ACL_FILE = os.environ["ACL_FILE"]
SECRET = os.environ["ACL_SECRET"].encode()
ADMIN = ("admin", os.environ.get("QDB_ADMIN_PASSWORD", "quest"))
PASS = FAIL = 0


def ok(cond, what):
    global PASS, FAIL
    PASS, FAIL = (PASS + 1, FAIL) if cond else (PASS, FAIL + 1)
    print(f"{'PASS' if cond else 'FAIL'}  {what}")


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(sub, groups=(), exp_in=600, secret=SECRET):
    h = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = b64(
        json.dumps({"sub": sub, "groups": list(groups), "exp": int(time.time()) + exp_in}).encode()
    )
    s = b64(hmac.new(secret, f"{h}.{p}".encode(), hashlib.sha256).digest())
    return f"{h}.{p}.{s}"


def http(path, token=None, basic=None, data=None):
    req = urllib.request.Request(HTTP + path, data=data, method="POST" if data else "GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if basic:
        req.add_header(
            "Authorization", "Basic " + base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            return r.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"error": body.decode(errors="replace")}


def sql(q, token=None, basic=None):
    return http("/exec?query=" + urllib.parse.quote(q), token=token, basic=basic)


def allowed(q, token):
    code, d = sql(q, token)
    return code == 200 and "error" not in d


def grants(text):
    with open(ACL_FILE, "w") as f:
        f.write(text)
    time.sleep(2.5)  # re-read on change (mtime, checked at most every ~1 s)


class Stream:
    def __init__(self, statement, token=None):
        self.q = queue.Queue()
        conf = f"ws::addr={PUBSUB};" + (f"token={token};" if token else "")
        threading.Thread(target=self._run, args=(conf, statement), daemon=True).start()

    def _run(self, conf, statement):
        try:
            db = questdb.connect(conf)
            with db.query(statement) as result:
                for rb in result.iter_arrow():
                    self.q.put(("ROWS", rb.num_rows))
            self.q.put(("END", "ended"))
        except Exception as e:  # noqa: BLE001
            self.q.put(("END", str(e)))

    def wait(self, kind, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                k, v = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if k == kind or k == "END":
                return k, v
        return None, None


code, d = sql("drop table if exists acl_a", basic=ADMIN)
sql("drop table if exists acl_b", basic=ADMIN)
sql(
    "create table acl_a (ts timestamp, sym symbol, px double, secret double) timestamp(ts) partition by day wal",
    basic=ADMIN,
)
sql("create table acl_b (ts timestamp, v long) timestamp(ts) partition by day wal", basic=ADMIN)
sql("insert into acl_a values (now(), 'A', 1.0, 42.0)", basic=ADMIN)
sql("insert into acl_b values (now(), 1)", basic=ADMIN)
time.sleep(1.5)
grants(
    "user:alice select acl_a\n"
    "group:quant select acl_a(ts, sym, px)\n"
    "user:feeder insert acl_b\n"
    "user:ops admin\n"
)
alice, quant, feeder, ops, nobody = (
    jwt("alice"),
    jwt("q1", ["quant"]),
    jwt("feeder"),
    jwt("ops"),
    jwt("nobody"),
)

print("--- REST")
code, _ = sql("select 1")
ok(code == 401, f"no credentials -> 401 ({code})")
ok(
    sql("select count() from acl_a", jwt("alice", secret=b"wrong-secret-wrong-secret-0000"))[0]
    == 401,
    "forged signature -> 401",
)
ok(sql("select count() from acl_a", jwt("alice", exp_in=-120))[0] == 401, "expired token -> 401")
ok(allowed("select * from acl_a", alice), "alice: select acl_a")
ok(not allowed("select * from acl_b", alice), "alice: acl_b denied")
ok(allowed("select ts, sym, px from acl_a", quant), "group quant: granted columns")
ok(not allowed("select secret from acl_a", quant), "group quant: other column denied")
ok(
    not allowed("select * from acl_a", quant),
    "group quant: select * denied (includes a column not granted)",
)
ok(not allowed("insert into acl_a values (now(), 'B', 2.0, 0.0)", alice), "alice: insert denied")
ok(not allowed("drop table acl_b", alice), "alice: DDL denied")
ok(not allowed("select * from acl_a", nobody), "no grants: denied")
ok(
    allowed("create table acl_tmp (ts timestamp) timestamp(ts) partition by day wal", ops)
    and allowed("drop table acl_tmp", ops),
    "admin: DDL",
)
code, d = http("/write", token=feeder, data=b"acl_b v=2i\n")
ok(code in (200, 204), f"feeder: ILP/HTTP insert into acl_b ({code} {d})")
code, d = http("/write", token=feeder, data=b"acl_a,sym=Z px=1.0\n")
ok(code >= 400, f"feeder: ILP/HTTP insert into acl_a denied ({code})")
code, d = http("/write", token=alice, data=b"acl_b v=3i\n")
ok(code >= 400, f"alice: ILP/HTTP insert denied ({code})")
ok(allowed("select * from tables()", alice), "alice: catalogue query allowed")
# system-admin gates must not open for a non-admin token (AbstractReadOnlySecurityContext allows them)
# (query_activity() stays callable: for a non-admin it lists only the caller's own queries)
for fn in ("files('/')", "glob('/*')", "reload_config()"):
    ok(not allowed(f"select * from {fn}", alice), f"alice: {fn} denied")
    ok(not allowed(f"select * from {fn}", quant), f"group quant: {fn} denied")
ok(allowed("select * from files('/')", ops), "admin: files() allowed")
ok(allowed("select * from query_activity()", ops), "admin: query_activity() allowed")
ok(allowed("select * from tables()", quant), "group quant: catalogue query still allowed")
# a token whose subject is literally "admin" is not the superuser: only the `admin` grant is
imposter = jwt("admin", ["research"])
ok(not allowed("select * from acl_a", imposter), "token sub=admin without a grant: select denied")
ok(not allowed("drop table acl_a", imposter), "token sub=admin without a grant: DDL denied")
ok(sql("select count() from acl_a", basic=ADMIN)[0] == 200, "HTTP basic admin still works")
# anonymous ILP over TCP (when the port is published) must not write
ilp = os.environ.get("QDB_ILP_PORT")
if ilp:
    try:
        with socket.create_connection(("127.0.0.1", int(ilp)), timeout=2) as s:
            s.sendall(f"acl_b v=42i {time.time_ns()}\n".encode())
    except OSError:
        pass
    time.sleep(2)
    code, d = sql("select count() from acl_b where v = 42", basic=ADMIN)
    ok(code == 200 and d.get("dataset") == [[0]], f"anonymous ILP/TCP write rejected ({code} {d})")

print("--- QWP queries on the HTTP port (/read/v1)")
QWP = HTTP.split("://", 1)[1]


def qwp_rows(q, token):
    try:
        with questdb.connect(f"ws::addr={QWP};token={token};").query(q) as r:
            return sum(rb.num_rows for rb in r.iter_arrow())
    except Exception as e:  # noqa: BLE001
        return str(e)


ok(isinstance(qwp_rows("select * from acl_a", alice), int), "QWP: alice select acl_a")
ok(not isinstance(qwp_rows("select * from acl_b", alice), int), "QWP: alice acl_b denied")
ok(
    not isinstance(qwp_rows("select secret from acl_a", quant), int),
    "QWP: quant column not granted denied",
)

print("--- QWP ingestion: auto-create (10.3.0 authorizeAutoCreateOwner)")


def qwp_write(table, token):
    """One row over QWP ingestion; returns the exception text or None (errors may also arrive
    asynchronously, so callers check the outcome with an admin query)."""
    try:
        with questdb.Sender.from_conf(f"ws::addr={QWP};token={token};") as s:
            s.row(table, columns={"v": 7}, at=questdb.TimestampNanos.now())
            s.flush()
    except Exception as e:  # noqa: BLE001
        return str(e)
    return None


def table_exists(name):
    code, d = sql(f"select count() from tables() where table_name = '{name}'", basic=ADMIN)
    return code == 200 and d.get("dataset") == [[1]]


for t in ("acl_auto", "acl_auto2", "acl_auto3"):
    sql(f"drop table if exists {t}", basic=ADMIN)
grants(
    "user:alice select acl_a\n"
    "group:quant select acl_a(ts, sym, px)\n"
    "user:feeder insert acl_b\n"
    "user:feeder insert acl_auto\n"
    "user:ops admin\n"
)
err = qwp_write("acl_b", feeder)
time.sleep(2)
code, d = sql("select count() from acl_b where v = 7", basic=ADMIN)
ok(code == 200 and d.get("dataset") == [[1]], f"QWP: feeder insert into acl_b ({err} {d})")
err = qwp_write("acl_auto", feeder)
time.sleep(2)
ok(table_exists("acl_auto"), f"QWP: feeder with an insert grant auto-creates acl_auto ({err})")
err = qwp_write("acl_auto2", alice)
time.sleep(2)
ok(not table_exists("acl_auto2"), f"QWP: alice (no insert grant) cannot auto-create ({err})")
err = qwp_write("acl_auto3", feeder)
time.sleep(2)
# Known limitation (also ILP, and before 10.3.0): the create hooks carry no table name, so a
# principal with ANY insert grant may auto-create an (empty) table; its rows are still refused.
code, d = sql("select count() from acl_auto3", basic=ADMIN)
ok(
    not table_exists("acl_auto3") or d.get("dataset") == [[0]],
    f"QWP: feeder's rows into a table not granted are refused ({err})",
)
if table_exists("acl_auto3"):
    print("NOTE  acl_auto3 was created empty (create hooks have no table name; rows refused)")
for t in ("acl_auto", "acl_auto2", "acl_auto3"):
    sql(f"drop table if exists {t}", basic=ADMIN)
grants(
    "user:alice select acl_a\n"
    "group:quant select acl_a(ts, sym, px)\n"
    "user:feeder insert acl_b\n"
    "user:ops admin\n"
)

print("--- pub/sub port")
k, v = Stream("SUBSCRIBE acl_a SNAPSHOT ALL").wait("ROWS", 10)
ok(
    k == "END" and v and ("401" in v or "auth" in v.lower() or "unauthor" in v.lower()),
    f"no credentials refused ({v})",
)
k, v = Stream("SUBSCRIBE acl_a SNAPSHOT ALL", jwt("alice", exp_in=-120)).wait("ROWS", 10)
ok(k == "END", f"expired token refused ({v})")
k, v = Stream("SUBSCRIBE acl_b SNAPSHOT ALL", alice).wait("ROWS", 10)
ok(k == "END" and "denied" in str(v), f"alice: SUBSCRIBE acl_b denied ({v})")
k, v = Stream("SUBSCRIBE acl_a SNAPSHOT ALL", quant).wait("ROWS", 10)
ok(k == "END" and "denied" in str(v), f"quant (some columns): SUBSCRIBE needs every column ({v})")
k, v = Stream("HISTOGRAM acl_a FROM 0 TO 4000000000000000 BUCKET 86400000000", quant).wait(
    "ROWS", 10
)
ok(k == "ROWS", f"quant: HISTOGRAM needs select on any column ({k} {v})")
k, v = Stream(
    "HISTOGRAM acl_a FROM 0 TO 4000000000000000 BUCKET 86400000000 WHERE sym IN ('A')", quant
).wait("ROWS", 10)
ok(k == "ROWS", f"quant: HISTOGRAM WHERE on a granted column allowed ({k} {v})")
k, v = Stream(
    "HISTOGRAM acl_a FROM 0 TO 4000000000000000 BUCKET 86400000000 WHERE secret IN ('1')", quant
).wait("ROWS", 10)
ok(k == "END" and "denied" in str(v), f"quant: HISTOGRAM WHERE on an ungranted column denied ({v})")
s = Stream("SUBSCRIBE acl_a SNAPSHOT ALL", alice)
k, v = s.wait("ROWS", 10)
ok(k == "ROWS", f"alice: SUBSCRIBE acl_a streams ({k} {v})")
sql("insert into acl_a values (now(), 'A', 2.0, 43.0)", basic=ADMIN)
k, v = s.wait("ROWS", 10)
ok(k == "ROWS", f"alice: live row arrives ({k} {v})")
t0 = time.time()
grants("group:quant select acl_a(ts, sym, px)\nuser:feeder insert acl_b\nuser:ops admin\n")
k, v = s.wait("END", 15)
ok(
    k == "END" and time.time() - t0 < 12,
    f"revoke mid-stream ends the stream in {time.time() - t0:.1f} s ({v})",
)
ok(not allowed("select * from acl_a", alice), "revoked: REST denied too")

print("--- stream outlives neither its token nor its group")
grants(
    "user:alice select acl_a\ngroup:quant select acl_a\nuser:feeder insert acl_b\nuser:ops admin\n"
)
short = jwt("alice", exp_in=8)
s = Stream("SUBSCRIBE acl_a SNAPSHOT ALL", short)
k, v = s.wait("ROWS", 10)
ok(k == "ROWS", f"short-lived token (8 s): stream starts ({k} {v})")
t0 = time.time()
k, v = s.wait("END", 20)
ok(
    k == "END" and 5 <= time.time() - t0 <= 15 and "expired" in str(v),
    f"stream ends when the token's exp passes, {time.time() - t0:.1f} s after start ({v})",
)
k, v = Stream("SUBSCRIBE acl_a SNAPSHOT ALL", jwt("alice", exp_in=600)).wait("ROWS", 10)
ok(k == "ROWS", f"a fresh token resubscribes ({k} {v})")
s = Stream("SUBSCRIBE acl_a SNAPSHOT ALL", jwt("q1", ["quant"]))
k, v = s.wait("ROWS", 10)
ok(k == "ROWS", f"group member streams through the group grant ({k} {v})")
t0 = time.time()
grants("user:alice select acl_a\nuser:feeder insert acl_b\nuser:ops admin\n")  # group line removed
k, v = s.wait("END", 15)
ok(
    k == "END" and "denied" in str(v),
    f"group grant removed: stream ends in {time.time() - t0:.1f} s ({v})",
)

print("--- an open :9010 connection is rechecked on every new query (expiry, revoke)")
HIST = "HISTOGRAM acl_a FROM 0 TO 4000000000000000 BUCKET 86400000000"
GRANT_ALICE = "user:alice select acl_a\nuser:feeder insert acl_b\nuser:ops admin\n"


def attempt(db, statement, wait=6):
    """Runs one statement on an open connection: 'rows' (a result arrived), 'error: <text>', or
    'open' (still streaming without a row after `wait` s; the caller drops the connection)."""
    out = queue.Queue()

    def run():
        try:
            with db.query(statement) as r:
                for _ in r.iter_arrow():
                    out.put("rows")
                    return
            out.put("rows")
        except Exception as e:  # noqa: BLE001
            out.put(f"error: {e}")

    threading.Thread(target=run, daemon=True).start()
    try:
        return out.get(timeout=wait)
    except queue.Empty:
        return "open"


grants(GRANT_ALICE)
db = questdb.connect(f"ws::addr={PUBSUB};token={jwt('alice', exp_in=600)};")
ok(
    all(attempt(db, HIST) == "rows" for _ in range(3)),
    "valid token: repeated queries on one connection work",
)
# expiry: HISTOGRAM and SUBSCRIBE on connections opened with a short-lived token
db_h = questdb.connect(f"ws::addr={PUBSUB};token={jwt('alice', exp_in=8)};")
db_s = questdb.connect(f"ws::addr={PUBSUB};token={jwt('alice', exp_in=8)};")
ok(attempt(db_h, HIST) == "rows", "before expiry: HISTOGRAM answered")
time.sleep(10)
r = attempt(db_h, HIST)
ok(
    r.startswith("error") and "expired" in r,
    f"after expiry: HISTOGRAM on the open connection refused ({r})",
)
r = attempt(db_s, "SUBSCRIBE acl_a SNAPSHOT ALL")
ok(
    r.startswith("error") and "expired" in r,
    f"after expiry: SUBSCRIBE on the open connection refused ({r})",
)
# revoke: the grant is removed while the connection stays open; a later grant is picked up too
db_h = questdb.connect(f"ws::addr={PUBSUB};token={jwt('alice', exp_in=600)};")
db_s = questdb.connect(f"ws::addr={PUBSUB};token={jwt('alice', exp_in=600)};")
ok(attempt(db_h, HIST) == "rows", "before revoke: HISTOGRAM answered")
grants("user:feeder insert acl_b\nuser:ops admin\n")
r = attempt(db_h, HIST)
ok(
    r.startswith("error") and "denied" in r,
    f"after revoke: HISTOGRAM on the open connection refused ({r})",
)
r = attempt(db_s, "SUBSCRIBE acl_a SNAPSHOT ALL")
ok(
    r.startswith("error") and "denied" in r,
    f"after revoke: SUBSCRIBE on the open connection refused ({r})",
)
grants(GRANT_ALICE)
ok(attempt(db_h, HIST) == "rows", "grant restored: the same connection answers again")

print("--- :9000 QWP connection after a revoke (A15)")
ok(isinstance(qwp_rows("select * from acl_a", alice), int), "fresh connection: alice select acl_a")
conn = questdb.connect(f"ws::addr={QWP};token={alice};")


def qwp_on(db, q):
    try:
        with db.query(q) as r:
            return sum(rb.num_rows for rb in r.iter_arrow())
    except Exception as e:  # noqa: BLE001
        return str(e)


ok(
    isinstance(qwp_on(conn, "select * from acl_a"), int),
    "open connection: select acl_a before revoke",
)
grants("user:feeder insert acl_b\nuser:ops admin\n")
r = qwp_on(conn, "select * from acl_a")
ok(not isinstance(r, int), f"open :9000 QWP connection after revoke: select acl_a denied ({r})")
grants(GRANT_ALICE)

print("--- catalogue functions and SHOW for a table without a grant")
# Objects a principal may not read are hidden: the answer is the one for a table that does not exist.
GRANT_ALICE_QUANT = "user:alice select acl_a\ngroup:quant select acl_a(ts, sym, px)\nuser:ops admin\n"
grants(GRANT_ALICE_QUANT)
for stmt in (
    "select * from table_columns('{t}')",
    "select * from table_partitions('{t}')",
    "show columns from {t}",
    "show partitions from {t}",
    "show create table {t}",
):
    c1, d1 = sql(stmt.format(t="acl_b"), alice)  # exists, no grant
    c2, d2 = sql(stmt.format(t="acl_no_such_table"), alice)  # does not exist
    e1 = str(d1.get("error", "")).replace("acl_b", "T")
    e2 = str(d2.get("error", "")).replace("acl_no_such_table", "T")
    ok(c1 >= 400 and e1 == e2 and "does not exist" in e1, f"alice: {stmt.split('{')[0].strip()} ... acl_b is hidden ({e1})")
    ok(allowed(stmt.format(t="acl_a"), alice), f"alice: {stmt.split('{')[0].strip()} ... acl_a (granted) works")
    ok(allowed(stmt.format(t="acl_b"), ops), f"admin: {stmt.split('{')[0].strip()} ... acl_b works")
code, d = sql("show tables", alice)
ok(code == 200 and [r[0] for r in d["dataset"]] == ["acl_a"], f"alice: SHOW TABLES lists only acl_a ({d.get('dataset')})")
for fn in ("tables()", "wal_tables()", "table_storage()"):
    code, d = sql(f"select * from {fn}", alice)
    ok(code == 200 and "acl_b" not in json.dumps(d["dataset"]), f"alice: {fn} does not list acl_b")
# read_parquet() has no security hook in QuestDB: it reads only below the import directory and refuses ..
for path in ("../db/acl_b~1/x/data.parquet", "/etc/passwd"):
    code, d = sql(f"select * from read_parquet('{path}')", alice)
    ok(code >= 400, f"alice: read_parquet('{path}') refused ({str(d.get('error'))[:80]})")
code, d = sql("select * from table_columns('acl_a')", quant)
if code == 200 and any(r[0] == "secret" for r in d["dataset"]):
    print("NOTE  a column-limited principal sees the names of the columns it may not read (catalogue functions)")
grants(GRANT_ALICE)

print("--- a missing table is answered like one the principal may not read (pub/sub)")
for statement in (
    "SUBSCRIBE {t} SNAPSHOT ALL",
    "HISTOGRAM {t} FROM 0 TO 4000000000000000 BUCKET 86400000000",
):
    k1, v1 = Stream(statement.format(t="acl_b"), nobody).wait("ROWS", 10)
    k2, v2 = Stream(statement.format(t="acl_missing"), nobody).wait("ROWS", 10)
    n1, n2 = str(v1).replace("acl_b", "T"), str(v2).replace("acl_missing", "T")
    ok(k1 == "END" and "denied" in n1 and n1 == n2, f"no grants, {statement.split()[0]}: same answer for both ({n1} / {n2})")
    k3, v3 = Stream(statement.format(t="acl_missing"), ops).wait("ROWS", 10)
    ok(k3 == "END" and "does not exist" in str(v3), f"admin, {statement.split()[0]}: a missing table is reported ({v3})")

print("--- :9000 QWP connection: token expiry and a revoked admin")
conn = questdb.connect(f"ws::addr={QWP};token={jwt('alice', exp_in=8)};")
ok(isinstance(qwp_on(conn, "select * from acl_a"), int), "token valid: select acl_a")
time.sleep(10)
r = qwp_on(conn, "select * from acl_a")
ok(isinstance(r, int), f"within the 30 s clock skew the verifier allows the token still works ({r})")
time.sleep(32)
r = qwp_on(conn, "select * from acl_a")
ok(not isinstance(r, int), f"after exp (+30 s skew): the open connection is refused ({r})")
ok(isinstance(qwp_rows("select * from acl_a", alice), int), "a fresh token connects")
grants("user:ops admin\nuser:alice select acl_a\n")
conn = questdb.connect(f"ws::addr={QWP};token={ops};")
ok(isinstance(qwp_on(conn, "select * from files('/')"), int), "admin: files() on an open connection")
grants("user:ops select acl_a\nuser:alice select acl_a\n")  # admin line removed
r = qwp_on(conn, "select * from files('/')")
ok(not isinstance(r, int), f"revoked admin: files() on the same open connection is refused ({r})")
ok(isinstance(qwp_on(conn, "select * from acl_a"), int), "revoked admin keeps its table grant")
grants("user:ops admin\nuser:alice select acl_a\n")
r = qwp_on(conn, "select * from files('/')")
ok(isinstance(r, int), f"admin line restored: the same connection works again ({r})")
grants(GRANT_ALICE)

sql("drop table if exists acl_a", basic=ADMIN)
sql("drop table if exists acl_b", basic=ADMIN)
print(f"passed={PASS} failed={FAIL}")
sys.exit(1 if FAIL else 0)
