"""Preview-to-publish invariants, isolated from Docker and production state."""

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import apps
import publishing
import tools


class PublishingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = {"demo.py": "dashboard = make_dashboard()\n", "helper.py": "x = 1\n"}
        user = SimpleNamespace(groups=["quant"], is_admin=False)
        cfg = SimpleNamespace(
            apps_dir=self.temp.name,
            apps_groups=[],
            apps_per_user=5,
            public_url="http://portal.test",
        )
        self.app = SimpleNamespace(
            cfg=cfg,
            users={"alice": user, "bob": user},
            notebooks=SimpleNamespace(
                read=lambda u, n: self.source.get(n),
                list=lambda u: [{"path": n, "dir": False} for n in self.source],
            ),
            docker=SimpleNamespace(get_archive=Mock(side_effect=FileNotFoundError)),
        )
        self.app.apps = apps.Apps(self.app, cfg)
        self.app.apps.deploy = Mock()
        self.app.apps.status = Mock(return_value={"state": "running"})
        self.app.apps.delete = Mock(side_effect=lambda name: self.app.apps.db.pop(name))
        self.body = {
            "name": "demo-app",
            "notebook": "demo.py",
            "widget": "dashboard",
            "source_hash": hashlib.sha256(self.source["demo.py"].encode()).hexdigest(),
            "viewers": "group:quant",
            "title": "Demo",
            "include": ["helper.py"],
        }

    def test_preview_is_private_and_does_not_replace_live_app(self):
        self.app.apps.publish("alice", "demo-app", "demo.py", viewers=["all"])
        draft = publishing.prepare(self.app, "alice", self.body)["id"]
        self.assertEqual(self.app.apps.db["demo-app"]["current"], 1)
        self.assertEqual(self.app.apps.db[draft]["viewers"], [])
        self.assertFalse(self.app.apps.can_view("bob", draft))
        self.assertNotIn(draft, self.app.apps.visible("alice"))
        with self.assertRaises(tools.ToolError):
            publishing.own_preview(self.app, "bob", draft)

    def test_promotion_uses_frozen_source_and_helpers(self):
        draft = publishing.prepare(self.app, "alice", self.body)["id"]
        self.source["demo.py"] = "changed after preview"
        self.source["helper.py"] = "changed helper"
        out = publishing.promote(self.app, "alice", draft)
        folder = Path(self.temp.name) / "demo-app/v1"
        self.assertEqual((folder / "notebook.py").read_text(), "dashboard = make_dashboard()\n")
        self.assertEqual((folder / "lib/helper.py").read_text(), "x = 1\n")
        self.assertEqual(self.app.apps.db["demo-app"]["viewers"], ["group:quant"])
        self.assertEqual(out["version"], 1)
        self.assertNotIn(draft, self.app.apps.db)

    def test_failed_preview_deploy_is_not_stranded(self):
        real_delete = apps.Apps.delete.__get__(self.app.apps)
        self.app.apps.delete = Mock(side_effect=real_delete)
        self.app.docker.remove_managed = Mock()
        self.app.apps.deploy = Mock(side_effect=RuntimeError("docker down"))
        for _ in range(3):  # more attempts than the two-preview cap
            with self.assertRaises(RuntimeError):
                publishing.prepare(self.app, "alice", self.body)
        self.assertEqual([n for n, a in self.app.apps.db.items() if a.get("preview")], [])
        self.assertEqual(self.app.apps.delete.call_count, 3)

    def test_malformed_post_bodies_return_400(self):
        sent = []
        for body in (
            [],
            "text",
            5,
            {"include": "helper.py"},
            {"include": [1]},
            {"name": 7},
            {"viewers": {"a": 1}},
            {"notebook": ["x"]},
        ):
            h = SimpleNamespace(
                headers={"X-Qdb-Publish": "1"},
                app=self.app,
                read_json=lambda body=body: body,
                reply_json=lambda code, payload: sent.append((code, payload)),
            )
            self.assertTrue(publishing.post(h, "/api/publish/prepare", "alice"))
        self.assertEqual([c for c, _ in sent], [400] * 8)
        self.assertIn("include", sent[3][1]["error"])
        self.assertIn("JSON object", sent[0][1]["error"])

    def test_failed_preview_never_promotes(self):
        draft = publishing.prepare(self.app, "alice", self.body)["id"]
        self.app.apps.status.return_value = {"state": "error", "error": "broken notebook"}
        with self.assertRaisesRegex(tools.ToolError, "finish successfully"):
            publishing.promote(self.app, "alice", draft)
        self.assertNotIn("demo-app", self.app.apps.db)

    def test_changed_saved_source_is_rejected(self):
        self.source["demo.py"] = "changed source"
        with self.assertRaisesRegex(tools.ToolError, "differs"):
            publishing.prepare(self.app, "alice", self.body)
        self.assertEqual(self.app.apps.db, {})

    def test_changed_published_version_rejects_stale_preview(self):
        self.app.apps.publish("alice", "demo-app", "demo.py")
        draft = publishing.prepare(self.app, "alice", self.body)["id"]
        self.app.apps.publish("alice", "demo-app", "demo.py")
        with self.assertRaisesRegex(tools.ToolError, "changed since"):
            publishing.promote(self.app, "alice", draft)
        self.assertEqual(self.app.apps.db["demo-app"]["current"], 2)

    def test_runs_attach_source_and_detect_unsaved_run(self):
        with patch.object(
            publishing,
            "run_sources",
            return_value={
                "dashboard": {"notebook": "/notebooks/demo.py", "sha256": self.body["source_hash"]}
            },
        ):
            c = publishing.context(self.app, "alice", "dashboard")
            self.assertEqual(c["notebook"], "demo.py")
            self.assertTrue(c["source_matches_run"])
            self.source["demo.py"] = "saved newer source"
            self.assertTrue(publishing.context(self.app, "alice", "dashboard")["source_mismatch"])

    def test_cannot_use_another_owners_name(self):
        self.app.apps.publish("bob", "demo-app", "demo.py")
        with self.assertRaisesRegex(tools.ToolError, "another user"):
            publishing.prepare(self.app, "alice", self.body)

    def test_expired_preview_cannot_publish(self):
        draft = publishing.prepare(self.app, "alice", self.body)["id"]
        self.app.apps.db[draft]["expires"] = 0
        with self.assertRaisesRegex(tools.ToolError, "expired"):
            publishing.promote(self.app, "alice", draft)


if __name__ == "__main__":
    unittest.main()
