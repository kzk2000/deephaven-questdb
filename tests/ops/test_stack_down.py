"""Shutdown must preserve other checkouts and reconstruct custom Compose invocations."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from stack_down import shutdown_commands


def container(
    cid, project=None, root="/workspace/repo", service="questdb", network="ours", extra=None
):
    labels = dict(extra or {})
    if project:
        labels.update(
            {
                "com.docker.compose.project": project,
                "com.docker.compose.project.working_dir": root,
                "com.docker.compose.project.config_files": root
                + "/docker-compose.yml,/tmp/review/override.yml",
                "com.docker.compose.project.environment_file": "/tmp/review/secrets.env",
                "com.docker.compose.service": service,
            }
        )
    return {
        "Id": cid,
        "Config": {"Labels": labels},
        "State": {"Running": True},
        "NetworkSettings": {"Networks": {network: {}}},
    }


class ShutdownTest(unittest.TestCase):
    def test_scoped_shutdown_and_original_overrides(self):
        containers = [
            container("portal", "review", service="portal"),
            container("db", "review"),
            container("foreign-db", "other", root="/workspace/other", network="theirs"),
            container(
                "user",
                extra={
                    "io.qdb.portal.user": "alice",
                    "com.docker.compose.project": "image-build-project",
                },
            ),
            container("app", extra={"io.qdb.portal.app": "desk"}),
            container("foreign-user", network="theirs", extra={"io.qdb.portal.user": "bob"}),
            container("unrelated", network="ours"),
        ]
        networks = [
            {"Name": "ours", "Labels": {"com.docker.compose.project": "review"}},
            {"Name": "theirs", "Labels": {"com.docker.compose.project": "other"}},
        ]
        commands = shutdown_commands(containers, networks, Path("/workspace/repo"))
        self.assertEqual(
            commands[:3],
            [
                ["docker", "stop", "portal"],
                ["docker", "stop", "user", "app"],
                ["docker", "rm", "user", "app"],
            ],
        )
        self.assertEqual(
            commands[3],
            [
                "docker",
                "compose",
                "--project-directory",
                "/workspace/repo",
                "-p",
                "review",
                "--env-file",
                "/tmp/review/secrets.env",
                "-f",
                "/workspace/repo/docker-compose.yml",
                "-f",
                "/tmp/review/override.yml",
                "down",
            ],
        )
        self.assertEqual(len(commands), 4)

    def test_multiple_projects_and_repeat_after_shutdown(self):
        commands = shutdown_commands(
            [container("a", "base"), container("b", "tenants")], [], Path("/workspace/repo")
        )
        self.assertEqual(len(commands), 2)
        self.assertTrue(all(c[-1] == "down" and "-v" not in c for c in commands))
        self.assertEqual(shutdown_commands([], [], Path("/workspace/repo")), [])

    def test_missing_metadata_does_not_guess_default_project(self):
        c = container("db", "review")
        del c["Config"]["Labels"]["com.docker.compose.project.config_files"]
        with self.assertRaises(ValueError):
            shutdown_commands([c], [], Path("/workspace/repo"))


if __name__ == "__main__":
    unittest.main()
