"""Unit tests for the Claude integration (no Docker, no network): python3 docker/portal/test/test_claude.py"""

import base64
import hashlib
import io
import json
import os
import secrets
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import apprunner  # noqa: E402
import apps  # noqa: E402
import apps_tools  # noqa: E402, F401  (registers the app_* tools)
import chat  # noqa: E402
import dhexec  # noqa: E402
import mcpserver  # noqa: E402
import notebooks  # noqa: E402
import oauth  # noqa: E402
import tools  # noqa: E402
import tools_notebooks  # noqa: E402, F401  (registers the notebook_* tools)
import tools_questdb  # noqa: E402, F401  (registers the questdb_* tools)
import tools_run  # noqa: E402, F401  (registers the server and code tools)

RES = "https://mcp.example.com/mcp"


def pkce():
    v = secrets.token_urlsafe(48)
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


class OAuthTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.docs = {}
        self.o = oauth.OAuthServer(
            b"k" * 32,
            os.path.join(self.dir, "o.json"),
            "https://mcp.example.com",
            RES,
            "https://example.com/oauth/authorize",
            fetch=lambda u: self.docs[u],
        )

    def authorize(self, client_id, redirect, user="alice"):
        v, ch = pkce()
        client, p = self.o.check_authorize(
            {
                "client_id": client_id,
                "redirect_uri": redirect,
                "state": "s1",
                "response_type": "code",
                "code_challenge": ch,
                "code_challenge_method": "S256",
                "resource": RES,
            }
        )
        self.assertNotIn("error", p)
        self.assertTrue(self.o.check_consent(user, p, self.o.consent_token(user, p)))
        self.assertFalse(self.o.check_consent("mallory", p, self.o.consent_token(user, p)))
        loc = self.o.issue_code(user, client, p)
        code = dict(x.split("=", 1) for x in loc.split("?", 1)[1].split("&"))["code"]
        return code, v

    def test_dcr_pkce_refresh_reuse(self):
        c = self.o.register(
            {"client_name": "Claude", "redirect_uris": ["http://127.0.0.1/callback"]}
        )
        code, v = self.authorize(
            c["client_id"], "http://127.0.0.1:53111/callback"
        )  # any loopback port
        with self.assertRaises(oauth.OAuthError):
            self.o.token(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": pkce()[0],
                    "redirect_uri": "http://127.0.0.1:53111/callback",
                }
            )
        code, v = self.authorize(c["client_id"], "http://127.0.0.1:53111/callback")
        t = self.o.token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": v,
                "redirect_uri": "http://127.0.0.1:53111/callback",
                "client_id": c["client_id"],
            }
        )
        self.assertEqual(self.o.verify(t["access_token"]), "alice")
        with self.assertRaises(oauth.OAuthError):  # codes are single use
            self.o.token({"grant_type": "authorization_code", "code": code, "code_verifier": v})
        t2 = self.o.token({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
        self.assertEqual(self.o.verify(t2["access_token"]), "alice")
        with self.assertRaises(oauth.OAuthError):  # reuse of the rotated token revokes the grant
            self.o.token({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
        self.assertIsNone(self.o.verify(t2["access_token"]))

    def test_redirects_and_pkce_required(self):
        with self.assertRaises(oauth.OAuthError):
            self.o.register({"redirect_uris": ["http://evil.example.com/cb"]})
        c = self.o.register({"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]})
        with self.assertRaises(oauth.OAuthError):
            self.o.check_authorize(
                {"client_id": c["client_id"], "redirect_uri": "https://evil.example.com/cb"}
            )
        _, p = self.o.check_authorize({"client_id": c["client_id"], "response_type": "code"})
        self.assertEqual(p["error"][0], "invalid_request")  # no PKCE

    def test_cimd_pat_revoke(self):
        url = "https://client.example.com/oauth/metadata.json"
        self.docs[url] = {
            "client_id": url,
            "client_name": "Example",
            "redirect_uris": ["http://localhost/cb"],
        }
        code, v = self.authorize(url, "http://localhost:8765/cb")
        t = self.o.token({"grant_type": "authorization_code", "code": code, "code_verifier": v})
        pat = self.o.personal_token("alice", "laptop", 7)
        self.assertEqual(self.o.verify(pat), "alice")
        self.assertEqual(len(self.o.grants_of("alice")), 2)
        self.assertIsNone(self.o.verify(pat[:-2] + "xx"))
        self.assertEqual(self.o.revoke_user("alice"), 2)
        self.assertIsNone(self.o.verify(pat))
        self.assertIsNone(self.o.verify(t["access_token"]))


class FakeApp:
    def __init__(self):
        self.executor = dhexec.FakeExecutor()
        self.servers = type("S", (), {"state": {}})()
        self.users = type("U", (), {"get": lambda s, u: None})()
        self.apps = None


class McpTest(unittest.TestCase):
    def test_protocol(self):
        m = mcpserver.McpServer(FakeApp(), lambda u: "guide")
        st, r = m.handle(
            "alice",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            ),
        )
        self.assertEqual((st, r["result"]["protocolVersion"]), (200, "2025-06-18"))
        st, r = m.handle(
            "alice", json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        self.assertEqual((st, r), (202, None))
        st, r = m.handle("alice", json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        names = {t["name"] for t in r["result"]["tools"]}
        self.assertTrue({"run_code", "notebook_write", "questdb_query"} <= names)
        st, r = m.handle(
            "alice",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "run_code", "arguments": {"code": "z = 2 + 3\nz"}},
                }
            ),
        )
        self.assertIn("5", r["result"]["content"][0]["text"])
        self.assertFalse(r["result"]["isError"])
        for bad, outcome in (
            ({"name": "nope", "arguments": {"x": 1}}, "unknown-tool"),
            ({"name": "run_code", "arguments": "notadict"}, "bad-arguments"),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                st, r = m.handle(
                    "alice",
                    json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": bad}),
                )
            self.assertEqual(r["error"]["code"], mcpserver.INVALID_PARAMS)
            self.assertIn(f"-> {outcome}", buf.getvalue())
        st, r = m.handle("alice", json.dumps({"jsonrpc": "2.0", "id": 4, "method": "nope"}))
        self.assertEqual(r["error"]["code"], mcpserver.METHOD_NOT_FOUND)
        st, r = m.handle("alice", "{bad")
        self.assertEqual(st, 400)


class ToolsTest(unittest.TestCase):
    def test_paths_and_errors(self):
        self.assertEqual(notebooks.norm_path("notebooks/a/b.py", write=True), "a/b.py")
        for bad in ("../x.py", "a/../../x.py", ".hidden/x.py"):
            with self.assertRaises(tools.ToolError):
                notebooks.norm_path(bad, write=True)
        with self.assertRaisesRegex(tools.ToolError, "read-only"):
            notebooks.norm_path("shared/x.py", write=True)  # the repo copy is never writable
        self.assertEqual(notebooks.norm_path("shared/x.py"), "shared/x.py")  # but readable
        ctx = tools.Context(FakeApp(), "alice", "chat")
        r = tools.call(ctx, "run_code", {"code": "1/0"})
        self.assertIn("ZeroDivisionError", r["text"])
        self.assertNotIn("_qdb_assistant", r["text"])
        self.assertTrue(tools.call(ctx, "run_code", {})["is_error"])


class ChatTest(unittest.TestCase):
    def test_blocks_and_display(self):
        self.assertEqual(
            chat.clean_blocks(
                [{"type": "text", "text": ""}, {"type": "text", "text": "hi", "x": None}]
            ),
            [{"type": "text", "text": "hi"}],
        )
        d = chat.consolidate(
            [
                {"type": "user", "text": "q", "seq": 0},
                {"type": "text", "index": 0, "text": "a", "seq": 1},
                {"type": "text", "index": 0, "text": "b", "seq": 2},
                {"type": "tool_start", "id": "t", "name": "run_code", "input": {}, "seq": 3},
                {
                    "type": "tool_end",
                    "id": "t",
                    "name": "run_code",
                    "text": "ok",
                    "is_error": False,
                    "data": {},
                    "seconds": 0.1,
                    "seq": 4,
                },
            ]
        )
        self.assertIn("ab", json.dumps(d))


class AppsTest(unittest.TestCase):
    def test_ready_receipt_waits_for_container_health(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as directory:
            container = {
                "Id": "container-1",
                "Config": {"Labels": {}},
                "State": {"Running": True, "StartedAt": "now", "Health": {"Status": "starting"}},
            }
            docker = SimpleNamespace(inspect=Mock(return_value=container))
            registry = apps.Apps(
                SimpleNamespace(docker=docker), SimpleNamespace(apps_dir=directory)
            )
            registry.db["desk"] = {"owner": "alice"}
            receipt = {"ok": True, "fields": [{"name": "chart", "kind": "figure"}]}
            registry._status_cache["desk"] = (("container-1", "now"), receipt)
            self.assertEqual(registry.status("desk")["state"], "starting")
            container["State"]["Health"]["Status"] = "healthy"
            self.assertEqual(registry.status("desk")["state"], "running")
            container["State"]["Health"]["Status"] = "unhealthy"
            self.assertEqual(registry.status("desk")["state"], "error")
            # Surface real notebook failures even while health is still starting.
            container["State"]["Health"]["Status"] = "starting"
            receipt.update(ok=False, error="notebook failed")
            self.assertEqual(registry.status("desk")["error"], "notebook failed")

    def test_viewer_change_stops_old_key_before_deploy(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as directory:
            registry = apps.Apps(SimpleNamespace(users={}), SimpleNamespace(apps_dir=directory))
            registry.db["desk"] = {"owner": "alice", "viewers": ["all"], "desired": "running"}
            calls = []
            registry.stop = lambda name, reason: calls.append("stop")
            registry.deploy = lambda name: calls.append("deploy")
            registry.settings("desk", viewers=["user:bob"])
            self.assertEqual(calls, ["stop", "deploy"])
            calls.clear()
            registry.settings("desk", title="New title")
            self.assertEqual(calls, [])
            registry.deploy = Mock(side_effect=RuntimeError("build unavailable"))
            with self.assertRaises(RuntimeError):
                registry.settings("desk", viewers=[])
            self.assertEqual(calls, ["stop"])

    def test_publish_rechecks_owner_after_notebook_read(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            user = SimpleNamespace(groups=["quant"], is_admin=False)
            app = SimpleNamespace(users={"alice": user, "bob": user})
            cfg = SimpleNamespace(apps_dir=directory, apps_groups=[], apps_per_user=5)
            registry = apps.Apps(app, cfg)
            claimed = {"owner": "bob", "versions": [], "viewers": []}

            def read(user, path):
                registry.db["desk"] = claimed
                return "x = 1"

            app.notebooks = SimpleNamespace(read=read)
            with self.assertRaisesRegex(tools.ToolError, "taken"):
                registry.publish("alice", "desk", "notebooks/desk.py")
            self.assertEqual(claimed["versions"], [])

    def test_offboarded_owner_has_no_app_access(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            registry = apps.Apps(SimpleNamespace(users={}), SimpleNamespace(apps_dir=directory))
            registry.db["desk"] = {"owner": "alice", "viewers": ["all"]}
            self.assertFalse(registry.can_view("alice", "desk"))
            self.assertFalse(registry.can_manage("alice", "desk"))

    def test_viewers(self):
        self.assertEqual(
            apps.parse_viewers("group:Quant, user:bob  all"), ["group:quant", "user:bob", "all"]
        )
        for bad in ("quant", "team:x", "user:"):
            with self.assertRaises(tools.ToolError):
                apps.parse_viewers(bad)

    def test_runner(self):
        """The Application Mode runner, with stand-ins for Deephaven's modules."""
        import types

        d = tempfile.mkdtemp()
        dh, appmode, table = (
            types.ModuleType(n) for n in ("deephaven", "deephaven.appmode", "deephaven.table")
        )
        state = {}
        appmode.get_app_state = lambda: state
        Table = type(
            "Table", (), {"__module__": "deephaven.table", "size": 3, "is_refreshing": True}
        )
        table.Table = Table
        sys.modules.update(
            {"deephaven": dh, "deephaven.appmode": appmode, "deephaven.table": table}
        )
        try:
            nb, status = os.path.join(d, "nb.py"), os.path.join(d, "status.json")

            def run(src, fields=None):
                state.clear()
                with open(nb, "w") as f:
                    f.write(src)
                code = apprunner.runner_script("notebooks/desk.py", fields).replace(
                    "/qdb-app/notebook.py", nb
                )
                code = code.replace(json.dumps(apprunner.STATUS_FILE), json.dumps(status))
                exec(compile(code, "/qdb-app/run.py", "exec"), {"__name__": "__main__"})
                with open(status) as f:
                    return json.load(f)

            r = run(
                "from deephaven.table import Table\npositions = Table()\n_hidden = Table()\nn = 1\n"
            )
            self.assertTrue(r["ok"], r.get("error"))
            self.assertEqual([x["name"] for x in r["fields"]], ["positions"])
            self.assertIn("positions", state)
            r = run("from deephaven.table import Table\na = Table()\n", fields=["b"])
            self.assertFalse(r["ok"])
            self.assertIn("not created", r["error"])
            r = run("x = 1/0\n")
            self.assertIn("ZeroDivisionError", r["error"])
            self.assertIn("notebooks/desk.py", r["error"])
        finally:
            for n in ("deephaven", "deephaven.appmode", "deephaven.table"):
                sys.modules.pop(n, None)

    def test_tools_hidden_when_off(self):
        names = {t["name"] for t in tools.available(FakeApp())}
        self.assertNotIn("app_publish", names)


if __name__ == "__main__":
    unittest.main(verbosity=1)
