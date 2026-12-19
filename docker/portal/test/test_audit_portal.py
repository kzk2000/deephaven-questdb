"""Audit 2026-12 portal fixes: offboarding tombstone, executor fairness, malformed app status,
sso-user.sh failure exit, chat budget race, foreign containers, corrupt state files."""

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import app as portal_app  # noqa: E402
import apps  # noqa: E402
import auth  # noqa: E402
import chat  # noqa: E402
import dhexec  # noqa: E402
import dockerapi  # noqa: E402
import handler  # noqa: E402
import httputil  # noqa: E402

SECRET = "s" * 20


class Headers(dict):
    def get(self, k, d=None):
        for key, v in self.items():
            if key.lower() == k.lower():
                return v
        return d


class ProxyAppCase(unittest.TestCase):
    def setUp(self):
        cfg = SimpleNamespace(
            auth="proxy",
            proxy_secret=SECRET,
            group_prefix="qdb-",
            mcp_stale_days=7,
            default_mem="2g",
            default_cpus=1,
            group_limits={},
        )
        state = {}
        users = auth.ProxyUsers(cfg, state)
        self.app = portal_app.App.__new__(portal_app.App)
        self.app.cfg, self.app.users = cfg, users
        self.app.servers = SimpleNamespace(state=state, _save_state=Mock(), stop=Mock())
        self.app.oauth = SimpleNamespace(revoke_user=Mock(return_value=1))
        self.app.executor = SimpleNamespace(reset=Mock())
        self.app.apps = None
        self.app.groups_changed = Mock()

    def request(self, name="bob"):
        h = handler.Handler.__new__(handler.Handler)
        h.app = self.app
        h.headers = Headers(
            {
                "X-Qdb-Proxy-Secret": SECRET,
                "X-Auth-Request-Preferred-Username": name,
                "X-Auth-Request-Groups": "qdb-quant",
            }
        )
        return h._user()


class OffboardTombstoneTest(ProxyAppCase):
    def test_old_session_does_not_undo_offboarding(self):
        self.assertEqual(self.request(), ("bob", None))
        self.app.offboard("bob")
        user, err = self.request()  # the leaver's cookie is still accepted by oauth2-proxy
        self.assertIsNone(user)
        self.assertIn("offboarded", err)
        self.assertIsNone(self.app.users.get("bob"))
        self.assertFalse(self.app.mcp_user_ok("bob"))
        self.assertEqual(self.app.users.state["bob"]["groups"], [])  # not restored

    def test_survives_restart_and_admin_can_reenable(self):
        self.request()
        self.app.offboard("bob")
        saved = json.loads(json.dumps(self.app.users.state))  # what a restart reloads
        self.app.users.state.clear()
        self.app.users.state.update(saved)
        self.assertIsNotNone(self.request()[1])
        self.assertTrue(self.app.reenable("bob"))
        self.assertEqual(self.request(), ("bob", None))
        self.assertFalse(self.app.reenable("bob"))

    def test_other_users_unaffected(self):
        self.request("bob")
        self.app.offboard("bob")
        self.assertEqual(self.request("carol"), ("carol", None))


class HeaderTrustTest(ProxyAppCase):
    """Gaps the audit listed: proxy secret, reserved names, and the forward-auth decision."""

    def handler(self, name="bob", secret=SECRET, host="bob.dh.test"):
        h = handler.Handler.__new__(handler.Handler)
        h.app = self.app
        h.headers = Headers(
            {
                "X-Qdb-Proxy-Secret": secret,
                "X-Auth-Request-Preferred-Username": name,
                "X-Auth-Request-Groups": "qdb-quant",
                "X-Forwarded-Host": host,
            }
        )
        h.sent = []
        h.reply = lambda code, *a, **k: h.sent.append(code)
        return h

    def test_wrong_proxy_secret_is_forbidden(self):
        self.assertEqual(self.handler(secret="guess")._user(), (None, "forbidden"))

    def test_reserved_and_app_names_refused(self):
        for name in ("auth", "portal", "app-x", "Bad Name"):
            user, err = self.handler(name)._user()
            self.assertIsNone(user, name)
            self.assertIn("cannot be used", err)

    def test_authz_owner_admin_and_stranger(self):
        self.app.apps = None
        self.app.servers.host_of = lambda u: f"{u}.dh.test"
        h = self.handler("bob", host="bob.dh.test")
        h._authz()
        h2 = self.handler("bob", host="carol.dh.test")
        h2._authz()
        self.assertEqual((h.sent, h2.sent), ([200], [403]))

    def test_authz_refuses_offboarded_owner(self):
        self.app.apps = None
        self.app.servers.host_of = lambda u: f"{u}.dh.test"
        self.handler()._authz()
        self.app.offboard("bob")
        h = self.handler()
        h._authz()
        self.assertEqual(h.sent, [403])


class ExecutorFairnessTest(unittest.TestCase):
    def test_stuck_user_cannot_take_the_pool(self):
        release = threading.Event()

        class Stuck(dhexec.FakeExecutor):
            def _execute(self, user, script, path):
                if user == "evil":
                    release.wait(30)
                    return {"ok": True}
                return super()._execute(user, script, path)

        ex = Stuck(timeout=1)
        self.addCleanup(release.set)
        results = [ex.run("evil", "run", "pass", timeout=1) for _ in range(20)]
        self.assertGreaterEqual(sum(1 for r in results if r.get("ok") is False), 18)
        t0 = time.time()
        r = ex.run("alice", "run", "x = 1", timeout=10)
        self.assertTrue(r["ok"], r)
        self.assertLess(time.time() - t0, 5)
        release.set()
        time.sleep(0.5)
        self.assertEqual(ex._inflight, {})

    def test_timeout_is_clamped(self):
        ex = dhexec.FakeExecutor()
        seen = []
        ex._pool = SimpleNamespace(
            submit=lambda *a: SimpleNamespace(
                result=lambda timeout: seen.append(timeout) or {"ok": True},
                add_done_callback=lambda f: None,
            )
        )
        ex.run("alice", "run", "pass", timeout=10**9)
        self.assertEqual(seen, [dhexec.Executor.MAX_TIMEOUT])


class MalformedStatusTest(unittest.TestCase):
    def test_non_dict_status_json_is_only_that_apps_error(self):
        for payload in (b"[]", b'"x"', b"7", b'{"ok": true, "fields": 5}'):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                ti = tarfile.TarInfo("status.json")
                ti.size = len(payload)
                tar.addfile(ti, io.BytesIO(payload))
            container = {
                "Id": "c1",
                "Config": {"Labels": {}},
                "State": {"Running": True, "StartedAt": "t"},
            }
            docker = SimpleNamespace(
                inspect=Mock(return_value=container), get_archive=Mock(return_value=buf.getvalue())
            )
            with tempfile.TemporaryDirectory() as d:
                reg = apps.Apps(SimpleNamespace(docker=docker), SimpleNamespace(apps_dir=d))
                reg.db["desk"] = {"owner": "alice"}
                st = reg.status("desk")  # must not raise
                self.assertIn(st["state"], ("error", "running"), payload)
                self.assertIsInstance(st.get("fields", []), list)


class DisableScriptTest(unittest.TestCase):
    def run_disable(self, portal_ok):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "docker/portal").mkdir(parents=True)
            script = root / "docker/portal/sso-user.sh"
            script.write_text((HERE.parent / "sso-user.sh").read_text())
            (root / ".env").write_text("KEYCLOAK_ADMIN_PASSWORD=x\n")
            bin_ = root / "bin"
            bin_.mkdir()
            fake = bin_ / "docker"
            fake.write_text(
                '#!/bin/bash\nif [ "$1 $2" = "exec portal" ]; then exit %d; fi\n'
                'case "$*" in *"get users"*) echo uid1;; esac\nexit 0\n' % (0 if portal_ok else 1)
            )
            fake.chmod(0o755)
            return subprocess.run(
                ["bash", str(script), "disable", "bob"],
                env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_failure_exits_nonzero_without_success_line(self):
        r = self.run_disable(portal_ok=False)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("disabled, server stopped", r.stdout)
        self.assertIn("FAILED", r.stderr)

    def test_success_exits_zero(self):
        r = self.run_disable(portal_ok=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("disabled, server stopped", r.stdout)


class ChatBudgetRaceTest(unittest.TestCase):
    def test_concurrent_adds_are_not_lost(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "u", "usage.json")

            def work():
                for _ in range(50):
                    chat.Budget(path, 10**9).add({"input_tokens": 10})  # a new object per call

            ts = [threading.Thread(target=work) for _ in range(16)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(chat.Budget(path, 10**9).used(), 16 * 50 * 10)


class ForeignContainerTest(unittest.TestCase):
    def docker(self, labels):
        dk = dockerapi.Docker.__new__(dockerapi.Docker)
        dk.inspect = Mock(return_value={"Config": {"Labels": labels}})
        dk.remove = Mock()
        return dk

    def test_foreign_container_is_not_removed(self):
        dk = self.docker({"com.docker.compose.service": "db"})
        with self.assertRaises(PermissionError):
            dk.remove_managed("app-db")
        dk.remove.assert_not_called()

    def test_own_container_is_removed(self):
        dk = self.docker({f"{dockerapi.LABEL}.app": "x"})
        dk.remove_managed("app-x")
        dk.remove.assert_called_once_with("app-x")


class StateAndLogTest(unittest.TestCase):
    def test_corrupt_state_is_kept_not_silently_reset(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            Path(p).write_text("{broken")
            self.assertEqual(httputil.load_json(p, {}), {})
            self.assertEqual(len([f for f in os.listdir(d) if ".corrupt-" in f]), 1)
            self.assertEqual(httputil.load_json(os.path.join(d, "none.json"), 5), 5)

    def test_server_key_is_not_logged(self):
        h = handler.Handler.__new__(handler.Handler)
        h.address_string = lambda: "1.2.3.4"
        buf = io.StringIO()
        old, sys.stdout = sys.stdout, buf
        try:
            h.log_message('"%s" %s', "GET /ide/?psk=abc123&x=1 HTTP/1.1", 200)
        finally:
            sys.stdout = old
        self.assertNotIn("abc123", buf.getvalue())
        self.assertIn("x=1", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
