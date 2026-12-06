"""Audit fixes: host names, SSRF guard, tool audit log, pending-run expiry, capabilities."""

import io
import socket
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import containers
import dhexec
import dockerapi
import oauth
import servers
import tools


class HostLabelTest(unittest.TestCase):
    def test_injective(self):
        names = ["a.b", "a_b", "a-b", "a", "a--b", "a-", "a.b.c", "a_b.c", "ab", "a-b-c"]
        labels = [containers.host_label(n) for n in names]
        self.assertEqual(len(set(labels)), len(names))

    def test_plain_names_unchanged_and_valid_dns(self):
        self.assertEqual(containers.host_label("alice"), "alice")
        self.assertEqual(containers.host_label("a-b"), "a-b")
        for n in ["a.b", "a_b", "x" + "_" * 5 + "y" * 20, "a-"]:
            lab = containers.host_label(n)
            self.assertRegex(lab, r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
            self.assertLessEqual(len(lab), 63)
            self.assertIn("--", lab)

    def test_no_plain_name_equals_a_hashed_label(self):
        # a plain label never contains '--'; hashed ones always do
        self.assertNotIn("--", containers.host_label("a-b-c"))
        self.assertIn("--", containers.host_label("a--b"))

    def test_host_of_and_collision(self):
        s = servers.Servers.__new__(servers.Servers)
        s.cfg = SimpleNamespace(domain="dh.test")
        hosts = {s.host_of(n) for n in ("a.b", "a_b", "a-b")}
        self.assertEqual(len(hosts), 3)

    def test_caps_dropped(self):
        c = dockerapi.CONTAINER_CAPS
        self.assertEqual(c["CapDrop"], ["ALL"])
        self.assertNotIn("NET_RAW", c["CapAdd"])


class FetchGuardTest(unittest.TestCase):
    def test_public_address(self):
        for ip in (
            "127.0.0.1",
            "10.0.0.5",
            "192.168.1.1",
            "169.254.169.254",
            "::1",
            "fe80::1",
            "0.0.0.0",
            "100.64.0.1",
            "::ffff:127.0.0.1",
            "fd00::1",
            "not-an-ip",
        ):
            self.assertFalse(oauth.public_address(ip), ip)
        for ip in ("93.184.216.34", "2606:4700:4700::1111"):
            self.assertTrue(oauth.public_address(ip), ip)

    def resolver(self, *ips):
        return lambda host, port, type=0: [(2, 1, 6, "", (ip, port)) for ip in ips]

    def test_rejects_non_https(self):
        with self.assertRaises(ValueError):
            oauth.fetch_metadata("http://example.com/x", resolve=self.resolver("93.184.216.34"))

    def test_rejects_private_and_mixed_resolution(self):
        for ips in (("10.0.0.1",), ("93.184.216.34", "127.0.0.1"), ("169.254.169.254",)):
            with self.assertRaises(ValueError):
                oauth.fetch_metadata("https://example.com/x", resolve=self.resolver(*ips))

    def test_connects_to_checked_ip_only(self):
        seen = {}

        class Conn:
            def __init__(self, host, ip, port, timeout):
                seen.update(host=host, ip=ip, port=port, timeout=timeout)

            def request(self, *a, **k):
                pass

            def getresponse(self):
                return SimpleNamespace(
                    status=200, read=lambda n, it=iter([b'{"a": 1}', b""]): next(it)
                )

            def close(self):
                pass

        out = oauth.fetch_metadata(
            "https://example.com/x", resolve=self.resolver("93.184.216.34"), connect=Conn
        )
        self.assertEqual(out, {"a": 1})
        self.assertEqual(seen["ip"], "93.184.216.34")
        self.assertEqual(seen["timeout"], oauth.FETCH_TIMEOUT)

    def make_conn(self, status, chunks):
        it = iter(chunks + [b""])

        class Conn:
            def __init__(self, *a):
                pass

            def request(self, *a, **k):
                pass

            def getresponse(self):
                return SimpleNamespace(status=status, read=lambda n: next(it))

            def close(self):
                pass

        return Conn

    def test_redirect_not_followed(self):
        for st in (301, 302, 307, 308):
            with self.assertRaises(ValueError):
                oauth.fetch_metadata(
                    "https://example.com/x",
                    resolve=self.resolver("93.184.216.34"),
                    connect=self.make_conn(st, []),
                )

    def test_size_limit(self):
        big = [b"x" * 8192] * 10
        with self.assertRaises(ValueError):
            oauth.fetch_metadata(
                "https://example.com/x",
                resolve=self.resolver("93.184.216.34"),
                connect=self.make_conn(200, big),
            )

    def test_cimd_refuses_internal_host(self):
        srv = oauth.OAuthServer.__new__(oauth.OAuthServer)
        srv.cimd_cache = {}
        srv.fetch = lambda url: oauth.fetch_metadata(url, resolve=self.resolver("10.1.1.1"))
        with self.assertRaises(oauth.OAuthError):
            srv._cimd("https://internal.example/client.json")

    def test_real_resolver_localhost_refused(self):
        with self.assertRaises((ValueError, OSError)):
            oauth.fetch_metadata("https://localhost/x")
        self.assertTrue(hasattr(socket, "getaddrinfo"))


class ToolAuditTest(unittest.TestCase):
    def setUp(self):
        self.state = {}
        app = SimpleNamespace(servers=SimpleNamespace(state=self.state))
        self.ctx = tools.Context(app, "alice", "mcp")
        tools.TOOLS["_t_ok"] = self.tool(lambda c, a: "fine")

        def boom(c, a):
            raise tools.ToolError("nope")

        def crash(c, a):
            raise RuntimeError("bad")

        tools.TOOLS["_t_err"] = self.tool(boom)
        tools.TOOLS["_t_crash"] = self.tool(crash)
        self.addCleanup(lambda: [tools.TOOLS.pop(k) for k in ("_t_ok", "_t_err", "_t_crash")])

    @staticmethod
    def tool(h):
        return {"handler": h, "input_schema": {"required": ["x"]}, "requires": None}

    def call(self, name, args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            out = tools.call(self.ctx, name, args)
        return out, buf.getvalue()

    def test_every_outcome_logged_and_counts_as_activity(self):
        cases = [
            ("_t_ok", {"x": 1}, "ok"),
            ("_t_err", {"x": 1}, "error"),
            ("_t_crash", {"x": 1}, "exception RuntimeError"),
            ("_t_ok", {}, "bad-arguments"),
            ("nope", {}, "unknown-tool"),
            ("_t_ok", "notadict", "bad-arguments"),
        ]
        for name, args, outcome in cases:
            self.state.clear()
            out, log = self.call(name, args)
            self.assertIn(f"-> {outcome}", log, (name, args))
            self.assertIn("last_tool", self.state["alice"], (name, args))
            self.assertEqual(out["is_error"], outcome != "ok")

    def test_truncates_and_hides_secrets(self):
        _, log = self.call("_t_ok", {"x": "y" * 500, "api_key": "SECRET123", "token": "T0K"})
        self.assertNotIn("SECRET123", log)
        self.assertNotIn("T0K", log)
        self.assertNotIn("y" * 80, log)


class PendingExpiryTest(unittest.TestCase):
    def make(self):
        ex = dhexec.Executor(timeout=1)
        self.addCleanup(ex._pool.shutdown, wait=False)
        return ex

    def fut(self, done):
        return SimpleNamespace(done=lambda: done, result=lambda: {"ok": True})

    def test_ttl_expiry(self):
        ex = self.make()
        ex.PENDING_TTL = 0
        ex._pending["r1"] = ("u", self.fut(False), "p", 0.0)
        self.assertFalse(ex.result("u", "r1")["ok"])
        self.assertEqual(ex._pending, {})

    def test_cap_drops_oldest(self):
        ex = self.make()
        ex.PENDING_MAX = 3
        now = dhexec.time.monotonic()
        for i in range(6):
            ex._pending[f"r{i}"] = ("u", self.fut(False), "p", now + i)
        ex.result("u", "r5")
        self.assertEqual(sorted(ex._pending), ["r3", "r4", "r5"])

    def test_normal_flow_still_works(self):
        ex = self.make()
        ex._pending["r"] = ("u", self.fut(True), "p", dhexec.time.monotonic())
        self.assertTrue(ex.result("u", "r")["ok"])
        self.assertNotIn("r", ex._pending)
        self.assertFalse(ex.result("other", "r")["ok"])


if __name__ == "__main__":
    unittest.main()
