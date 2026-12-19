"""Viewer-key rotation on group changes and offboarding, without Docker."""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as portal_app  # noqa: E402
import apps  # noqa: E402
import auth  # noqa: E402
import handler  # noqa: E402


def user(name, groups):
    return SimpleNamespace(name=name, groups=list(groups), is_admin="admin" in groups)


class RotationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.users = {"bob": user("bob", ["quant"])}
        self.app = SimpleNamespace(users=self.users)
        self.reg = apps.Apps(self.app, SimpleNamespace(apps_dir=tmp.name))
        self.calls = []
        self.reg.stop = lambda name, reason=None, desired="stopped": self.calls.append(
            ("stop", name)
        )
        self.reg.deploy = lambda name, version=None: self.calls.append(("deploy", name))
        # no background thread in unit tests: queue_rotation marks, drain_rotations runs
        self.reg._worker = SimpleNamespace(is_alive=lambda: True)

        def app(owner, viewers, **kw):
            return {"owner": owner, "viewers": viewers, "desired": "running", **kw}

        self.reg.db.update(
            {
                "quant-app": app("alice", ["group:quant"]),
                "risk-app": app("alice", ["group:risk"]),
                "open-app": app("alice", ["all"]),
                "bob-only": app("alice", ["user:bob"]),
                "bobs-own": app("bob", ["group:quant"]),
                "draft": app("alice", ["group:quant"], preview={"name": "x"}),
                "stopped-app": app("alice", ["group:quant"], desired="stopped"),
            }
        )

    def test_first_sign_in_rotates_nothing(self):
        state = {}
        pu = auth.ProxyUsers(SimpleNamespace(group_prefix="qdb-"), state)
        changed, old = pu.observe("bob", ["quant"])
        self.assertTrue(changed)
        self.assertIsNone(old)
        self.assertEqual(self.reg.groups_changed("bob", old), [])
        self.assertFalse(any(a.get("rotate_pending") for a in self.reg.db.values()))
        self.assertEqual(self.calls, [])

    def test_group_loss_rotates_only_affected_apps(self):
        self.users["bob"] = user("bob", ["risk"])  # lost quant, gained risk
        lost = self.reg.groups_changed("bob", ["quant"])
        self.assertEqual(
            lost, ["quant-app"]
        )  # not open/user:bob (still viewable), own, preview, stopped
        self.reg.drain_rotations()
        self.assertEqual(self.calls, [("stop", "quant-app"), ("deploy", "quant-app")])
        self.assertFalse(self.reg.db["quant-app"].get("rotate_pending"))

    def test_group_gain_rotates_nothing(self):
        self.users["bob"] = user("bob", ["quant", "risk"])
        self.assertEqual(self.reg.groups_changed("bob", ["quant"]), [])
        self.reg.drain_rotations()
        self.assertEqual(self.calls, [])

    def test_failed_redeploy_stays_stopped_and_does_not_raise(self):
        self.users["bob"] = user("bob", ["risk"])
        self.reg.deploy = Mock(side_effect=RuntimeError("docker down"))
        self.reg.groups_changed("bob", ["quant"])  # must not raise
        failures = self.reg.drain_rotations()
        self.assertEqual(self.calls, [("stop", "quant-app")])
        self.assertEqual(len(failures), 1)
        self.assertIn("quant-app", failures[0])
        self.assertFalse(
            self.reg.db["quant-app"].get("rotate_pending")
        )  # old key is dead; not retried

    def test_failed_stop_stays_pending_for_retry(self):
        self.users["bob"] = user("bob", ["risk"])
        self.reg.stop = Mock(side_effect=RuntimeError("busy"))
        self.reg.groups_changed("bob", ["quant"])
        self.assertTrue(self.reg.drain_rotations())
        self.assertTrue(self.reg.db["quant-app"]["rotate_pending"])

    def test_login_survives_rotation_and_token_errors(self):
        self.reg.lost_access = Mock(side_effect=RuntimeError("boom"))
        self.assertEqual(self.reg.groups_changed("bob", ["quant"]), [])
        fake = SimpleNamespace(
            apps=self.reg, users=SimpleNamespace(get=Mock(side_effect=RuntimeError("x")))
        )
        portal_app.App.groups_changed(fake, "bob", ["quant"])  # no exception

    def test_login_request_path_first_sign_in(self):
        state = {}
        pu = auth.ProxyUsers(SimpleNamespace(group_prefix="qdb-"), state)
        groups_changed = Mock()
        app = SimpleNamespace(
            cfg=SimpleNamespace(auth="proxy", group_prefix="qdb-"),
            users=pu,
            groups_changed=groups_changed,
            apps=SimpleNamespace(unblock=Mock()),
        )
        h = SimpleNamespace(
            app=app,
            _proxy_ok=lambda: True,
            headers={
                "X-Auth-Request-Preferred-Username": "bob",
                "X-Auth-Request-Groups": "/qdb-quant",
            },
        )
        self.assertEqual(handler.Handler._user(h), ("bob", None))
        groups_changed.assert_called_once_with("bob", None)

    def test_offboard_rotates_viewable_apps_and_stops_server_despite_failures(self):
        self.reg.stop = Mock(side_effect=lambda n, *a, **k: self.calls.append(("stop", n)))
        self.reg.deploy = Mock(side_effect=RuntimeError("docker down"))
        n, failures = self.reg.offboard("bob", ["quant"])
        self.assertEqual(n, 1)  # bobs-own
        self.assertEqual(
            sorted(c[1] for c in self.calls if c[0] == "stop"),
            ["bob-only", "bobs-own", "open-app", "quant-app"],
        )
        self.assertEqual(len(failures), 3)

        servers = SimpleNamespace(
            state={"bob": {"groups": ["quant"]}}, stop=Mock(), _save_state=Mock()
        )
        fake = SimpleNamespace(
            oauth=SimpleNamespace(revoke_user=lambda u: 2),
            servers=servers,
            cfg=SimpleNamespace(auth="proxy"),
            executor=SimpleNamespace(reset=Mock()),
            users=SimpleNamespace(get=lambda u: None),
            apps=SimpleNamespace(offboard=Mock(side_effect=RuntimeError("rotation blew up"))),
        )
        n, napps, failures = portal_app.App.offboard(fake, "bob")
        servers.stop.assert_called_once_with("bob")
        self.assertEqual((n, napps), (2, 0))
        self.assertEqual(failures, ["rotation blew up"])
        fake.apps.offboard.assert_called_once_with("bob", ["quant"])


if __name__ == "__main__":
    unittest.main()
