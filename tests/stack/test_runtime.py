"""Opt-in regression checks against disposable ACL and cold-storage QuestDB nodes.

QDB_REVIEW_ACL_URL=http://localhost:29000 QDB_REVIEW_ILP_PORT=29009
QDB_REVIEW_COLD_URL=http://localhost:19000 python -m unittest discover -s tests/stack -v
The ACL node uses the test-only credentials below and docker/portal/conf/acl.conf.
Never point the cold node at a production database: its tests exercise retention.
"""
import base64
import hashlib
import hmac
import json
import os
import socket
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid

SECRET = b"review-only-secret-not-production"

def token(user, groups):
    def b64(x):
        return base64.urlsafe_b64encode(x).rstrip(b"=").decode()
    h = b64(b'{"alg":"HS256","typ":"JWT"}')
    p = b64(json.dumps({"sub": user, "groups": groups, "exp": int(time.time()) + 300}).encode())
    return f"{h}.{p}." + b64(hmac.new(SECRET, f"{h}.{p}".encode(), hashlib.sha256).digest())

def query(url, sql, auth=None):
    req = urllib.request.Request(url + "/exec?" + urllib.parse.urlencode({"query": sql}),
                                 headers={"Authorization": auth} if auth else {})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)

def wait_for(fn, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return
        time.sleep(0.25)
    raise AssertionError("condition did not become true")

@unittest.skipUnless(os.environ.get("QDB_REVIEW_ACL_URL"), "requires disposable ACL node")
class AclRegression(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["QDB_REVIEW_ACL_URL"]
        self.admin = "Basic " + base64.b64encode(b"admin:review-admin-password").decode()
        self.table = "review_acl_" + uuid.uuid4().hex[:10]
        status, body = query(self.url, f"create table {self.table} (ts timestamp, v long) timestamp(ts) partition by day wal", self.admin)
        self.assertEqual(status, 200, body)

    def tearDown(self):
        query(self.url, f"drop table {self.table}", self.admin)

    def test_admin_username_does_not_grant_superuser(self):
        auth = "Bearer " + token("admin", ["research"])
        status, body = query(self.url, f"select * from {self.table}", auth)
        self.assertNotEqual(status, 200, body)
        status, body = query(self.url, f"drop table {self.table}", auth)
        self.assertNotEqual(status, 200, body)
        status, body = query(self.url, f"select * from {self.table}", self.admin)
        self.assertEqual(status, 200, body)

    def test_admin_group_and_quant_read_still_work(self):
        for user, groups in [("ops", ["admin"]), ("reader", ["quant"])]:
            status, body = query(self.url, f"select * from {self.table}", "Bearer " + token(user, groups))
            self.assertEqual(status, 200, body)

    def test_anonymous_tcp_cannot_write(self):
        port = int(os.environ.get("QDB_REVIEW_ILP_PORT", "29009"))
        try:
            with socket.create_connection(("localhost", port), timeout=2) as s:
                s.sendall(f"{self.table} v=42i {time.time_ns()}\n".encode())
        except (ConnectionRefusedError, ConnectionResetError):
            pass
        time.sleep(2)
        status, body = query(self.url, f"select count() from {self.table}", self.admin)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["dataset"], [[0]])

@unittest.skipUnless(os.environ.get("QDB_REVIEW_COLD_URL"), "requires disposable cold node")
class ColdRegression(unittest.TestCase):
    def test_expired_local_data_is_uploaded_before_drop(self):
        url = os.environ["QDB_REVIEW_COLD_URL"]
        table = "review_cold_" + uuid.uuid4().hex[:10]
        def q(sql):
            status, body = query(url, sql)
            self.assertEqual(status, 200, body)
            self.assertNotIn("error", body)
            return body.get("dataset")
        q(f"create table {table} (ts timestamp, id long) timestamp(ts) partition by day wal")
        try:
            q(f"insert into {table} values ('2026-10-01',1),('2026-10-02',2),('2026-10-03',3),('2026-10-20',4)")
            wait_for(lambda: q(f"select count() from {table}") == [[4]])
            q(f"alter table {table} set storage policy(to parquet 1d,to remote 2d,drop remote 7d)")
            wait_for(lambda: q(f"select count() from table_partitions('{table}') where isParquet") == [[3]])
            # No automatic agent cycles during this test (QDB_TIER_INTERVAL_SECONDS=3600).
            summary = json.loads(q("select tier_run()")[0][0])["tables"][table]
            self.assertEqual(summary["dropped"], 0, summary)
            self.assertEqual(summary["uploaded"], 3, summary)
            self.assertEqual(summary["remote"], 3, summary)
            self.assertEqual(q(f"select id from {table} order by id"), [[1], [2], [3], [4]])
            summary = json.loads(q("select tier_run()")[0][0])["tables"][table]
            self.assertEqual(summary["dropped"], 3, summary)
            self.assertEqual(q(f"select id from {table}"), [[4]])
        finally:
            q(f"drop table {table}")

if __name__ == "__main__":
    unittest.main()
