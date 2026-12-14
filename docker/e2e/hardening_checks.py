#!/usr/bin/env python3
"""Live checks of the pub/sub hardening (questdb-plugin/hardening) against DISPOSABLE servers only:
recreate   drop + recreate a test table: an open SUBSCRIBE ends with "table dropped or recreated"
           (no ACL needed; QDB_HTTP / QDB_PUBSUB)
handshake  20 raw TCP connections that never upgrade: those over the per-address cap (16) are closed
           at accept once the older ones are > 250 ms old, every pending one is closed after the
           handshake timeout (5 s), and a real SUBSCRIBE still works afterwards
basicjwt   (ACL server: ACL_FILE, ACL_SECRET) a stream authenticated with HTTP Basic user:<jwt>
           ends with "token expired" when the JWT's exp passes
  python3 hardening_checks.py recreate handshake [basicjwt]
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
import urllib.parse
import urllib.request

import questdb

HTTP = os.environ.get("QDB_HTTP", "http://127.0.0.1:39000")
PUBSUB = os.environ.get("QDB_PUBSUB", "127.0.0.1:39010")
if HTTP.rstrip("/").endswith(":9000") or PUBSUB.endswith(":9010"):
    sys.exit("refusing the live stack")
FAIL = 0


def ok(c, what):
    global FAIL
    FAIL += not c
    print(f"{'PASS' if c else 'FAIL'}  {what}", flush=True)


def sql(q, auth=None):
    req = urllib.request.Request(HTTP + "/exec?query=" + urllib.parse.quote(q))
    if auth:
        req.add_header("Authorization", auth)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


class Stream:
    def __init__(self, stmt, conf_extra=""):
        self.q = queue.Queue()
        self.rows = 0
        threading.Thread(target=self._run, args=(stmt, conf_extra), daemon=True).start()

    def _run(self, stmt, extra):
        try:
            with questdb.connect(f"ws::addr={PUBSUB};{extra}").query(stmt) as r:
                for rb in r.iter_arrow():
                    self.rows += rb.num_rows
            self.q.put("ended")
        except Exception as e:  # noqa: BLE001
            self.q.put(str(e))

    def end(self, timeout):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None


def recreate(auth=None):
    t = "test_e2e_recreate"
    sql(f"drop table if exists {t}", auth)
    sql(
        f"create table {t} (ts timestamp, sym symbol, v double) timestamp(ts) partition by hour wal",
        auth,
    )
    sql(f"insert into {t} values (now(), 'A', 1.0)", auth)
    time.sleep(1.5)
    st = Stream(f"SUBSCRIBE {t} SNAPSHOT ALL")
    time.sleep(2)
    t0 = time.time()
    sql(f"drop table {t}", auth)
    sql(
        f"create table {t} (ts timestamp, sym symbol, v double) timestamp(ts) partition by hour wal",
        auth,
    )
    e = st.end(10)
    ok(
        e is not None and "dropped or recreated" in e,
        f"drop+recreate ends the stream in {time.time() - t0:.1f}s ({e})",
    )
    st2 = Stream(f"SUBSCRIBE {t} SNAPSHOT ALL")
    time.sleep(1)
    sql(f"insert into {t} values (now(), 'B', 2.0)", auth)
    time.sleep(3)
    ok(st2.rows >= 1, f"resubscribe to the recreated table gets its rows ({st2.rows})")
    sql(f"drop table if exists {t}", auth)


def handshake():
    host, port = PUBSUB.rsplit(":", 1)
    socks = []
    for _ in range(16):
        s = socket.create_connection((host, int(port)), timeout=3)
        socks.append(s)
    time.sleep(0.6)  # the 16 are now older than 250 ms
    extra = []
    for _ in range(4):
        s = socket.create_connection((host, int(port)), timeout=3)
        extra.append(s)

    def closed(s, wait):
        s.settimeout(wait)
        try:
            return s.recv(1) == b""
        except (TimeoutError, socket.timeout):
            return False
        except OSError:
            return True

    n_extra_closed = sum(closed(s, 1.5) for s in extra)
    ok(
        n_extra_closed == 4,
        f"connections over the per-address cap closed at accept ({n_extra_closed}/4)",
    )
    t0 = time.time()
    n_old = sum(closed(s, max(0.1, 7 - (time.time() - t0))) for s in socks)
    ok(
        n_old == 16,
        f"un-upgraded connections closed by the handshake timeout ({n_old}/16, {time.time() - t0:.1f}s)",
    )
    for s in socks + extra:
        s.close()
    time.sleep(1)
    st = Stream(
        "SUBSCRIBE ingest_stats SNAPSHOT 1m"
        if not os.environ.get("ACL_FILE")
        else "SUBSCRIBE acl_a"
    )
    time.sleep(3)
    ok(st.end(0.1) is None, "a real SUBSCRIBE works after the flood")


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(sub, exp_in):
    secret = os.environ["ACL_SECRET"].encode()
    h = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = b64(json.dumps({"sub": sub, "groups": [], "exp": int(time.time()) + exp_in}).encode())
    return f"{h}.{p}.{b64(hmac.new(secret, f'{h}.{p}'.encode(), hashlib.sha256).digest())}"


def basicjwt():
    admin = "Basic " + base64.b64encode(b"admin:quest").decode()
    sql(
        "create table if not exists test_basic_jwt (ts timestamp, v double) timestamp(ts) partition by hour wal",
        admin,
    )
    sql("insert into test_basic_jwt values (now(), 1.0)", admin)
    with open(os.environ["ACL_FILE"], "w") as f:
        f.write("user:bjwt select test_basic_jwt\n")
    time.sleep(2.5)
    tok = jwt("bjwt", 8)
    st = Stream("SUBSCRIBE test_basic_jwt SNAPSHOT ALL", f"username=bjwt;password={tok};")
    time.sleep(3)
    early = st.end(0.1)
    ok(
        early is None and st.rows >= 1,
        f"Basic user:<jwt> stream accepted ({st.rows} rows, {early})",
    )
    e = st.end(15)
    ok(e is not None and "expired" in e, f"Basic-JWT stream ends when exp passes ({e})")
    sql("drop table if exists test_basic_jwt", admin)


for arg in sys.argv[1:]:
    print(f"--- {arg}")
    globals()[arg]() if arg != "recreate" or not os.environ.get("ACL_FILE") else recreate(
        "Basic " + base64.b64encode(b"admin:quest").decode()
    )
print(f"RESULT failed={FAIL}")
sys.exit(1 if FAIL else 0)
