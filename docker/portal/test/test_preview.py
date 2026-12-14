"""HTTP contract checks for the preview, using real routing and isolated service doubles."""

import http.client
import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import handler


class PreviewTest(unittest.TestCase):
    def setUp(self):
        users = SimpleNamespace(get=lambda name: SimpleNamespace(is_admin=name == "ops"))
        self.servers = SimpleNamespace(
            state={}, status=lambda user: {"state": "ready", "psk": "SECRET"}, ensure=Mock()
        )
        apps = SimpleNamespace(
            visible=lambda user: ["public"] if user == "alice" else [],
            get=lambda n: {
                "title": "Market desk",
                "owner": "bob",
                "current": 2,
                "secret": "PRIVATE",
            },
            status=lambda n: {"state": "running", "psk": "APP_SECRET", "error": "PRIVATE ERROR"},
            can_manage=lambda u, n: False,
        )
        app = SimpleNamespace(
            users=users,
            servers=self.servers,
            apps=apps,
            chat=SimpleNamespace(enabled=False),
            cfg=SimpleNamespace(
                auth="local",
                mcp_enabled=True,
                logout_url="/signout",
                public_url="http://portal.test",
            ),
        )

        class TestHandler(handler.Handler):
            def _session_user(self):
                return self.headers.get("X-Test-User")

            def log_message(self, *args):
                pass

        TestHandler.app = app
        self.app = app
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()

    def request(self, path, method="GET", user="alice", headers=None):
        conn = http.client.HTTPConnection(*self.http.server_address)
        h = dict(headers or {})
        if user:
            h["X-Test-User"] = user
        conn.request(method, path, headers=h)
        r = conn.getresponse()
        result = r.status, dict(r.getheaders()), r.read()
        conn.close()
        return result

    def test_overview_permission_filter_and_no_secrets(self):
        code, headers, body = self.request("/api/preview/overview")
        self.assertEqual(code, 200)
        payload = json.loads(body)
        self.assertEqual([a["name"] for a in payload["apps"]], ["public"])
        self.assertFalse(payload["user"]["is_admin"])
        self.assertFalse(payload["features"]["assistant"])
        self.assertNotIn(b"SECRET", body)
        self.assertNotIn(b"PRIVATE", body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(
            json.loads(self.request("/api/preview/overview", user="bob")[2])["apps"], []
        )
        self.assertTrue(
            json.loads(self.request("/api/preview/overview", user="ops")[2])["user"]["is_admin"]
        )

    def test_login_and_anonymous_api(self):
        self.assertEqual(self.request("/api/preview/overview", user=None)[0], 401)
        code, _, body = self.request("/preview/", user=None)
        self.assertEqual(code, 200)
        self.assertIn(b'value="/preview/"', body)
        code, _, body = self.request("/preview/assets/file.js", user=None)
        self.assertEqual(code, 200)  # the login page, never an asset
        self.assertIn(b'value="/preview/"', body)

    def test_assets_and_traversal(self):
        self.assertEqual(self.request("/preview")[0], 303)
        code, _, body = self.request("/preview/")
        self.assertEqual(code, 200, "Run npm ci && npm run build in docker/portal/frontend first")
        self.assertIn(b"Data Workspace", body)
        for path in (
            "/preview/assets/../../docker/portal.py",
            "/preview/assets/%2e%2e/portal.py",
            "/preview/portal.py",
        ):
            self.assertEqual(self.request(path)[0], 404)

    def test_start_requires_header_and_uses_authenticated_identity(self):
        self.assertEqual(self.request("/api/preview/server/start", "POST")[0], 403)
        self.servers.ensure.assert_not_called()
        code, _, _ = self.request(
            "/api/preview/server/start",
            "POST",
            headers={"X-Qdb-Preview": "1", "Origin": "http://portal.test"},
        )
        self.assertEqual(code, 200)
        self.servers.ensure.assert_called_once_with("alice")

    def test_failure_is_not_ready_and_does_not_leak_exception(self):
        self.servers.status = Mock(side_effect=RuntimeError("sensitive Docker internals"))
        code, _, body = self.request("/api/preview/overview")
        self.assertEqual(code, 503)
        self.assertNotIn(b"sensitive", body)

    def test_disabled_apps(self):
        self.app.apps = None
        payload = json.loads(self.request("/api/preview/overview")[2])
        self.assertEqual(payload["apps"], [])
        self.assertFalse(payload["features"]["apps"])


if __name__ == "__main__":
    unittest.main()
