#!/usr/bin/env python3
"""Stop Compose deployments owned by this checkout, retaining data volumes."""

import argparse
import json
import shlex
import subprocess
from pathlib import Path

PREFIX = "com.docker.compose."
PORTAL = "io.qdb.portal."


def labels(container):
    return container.get("Config", {}).get("Labels") or {}


def projects_for(containers, root):
    projects = {}
    for container in containers:
        meta = labels(container)
        workdir = meta.get(PREFIX + "project.working_dir")
        project = meta.get(PREFIX + "project")
        if not project or not workdir or Path(workdir).resolve() != root.resolve():
            continue
        files = meta.get(PREFIX + "project.config_files", "")
        if not files:
            raise ValueError(f"{project}: Compose file metadata is missing; refusing to guess")
        command = ["docker", "compose", "--project-directory", str(root), "-p", project]
        for env in meta.get(PREFIX + "project.environment_file", "").split(","):
            if env:
                command += ["--env-file", env]
        for file in files.split(","):
            command += ["-f", file]
        projects.setdefault(project, command)
    return projects


def shutdown_commands(containers, networks, root):
    projects = projects_for(containers, root)
    commands = []
    for project, compose in sorted(projects.items()):
        owned_networks = {
            network["Name"]
            for network in networks
            if (network.get("Labels") or {}).get(PREFIX + "project") == project
        }
        # Stop the portal first so its sweeper cannot recreate app containers.
        portals = [
            c["Id"]
            for c in containers
            if labels(c).get(PREFIX + "project") == project
            and labels(c).get(PREFIX + "service") == "portal"
            and c.get("State", {}).get("Running")
        ]
        if portals:
            commands.append(["docker", "stop", *portals])
        dynamic = [
            c["Id"]
            for c in containers
            if (PORTAL + "user" in labels(c) or PORTAL + "app" in labels(c))
            and owned_networks.intersection(c.get("NetworkSettings", {}).get("Networks", {}))
        ]
        if dynamic:
            commands += [["docker", "stop", *dynamic], ["docker", "rm", *dynamic]]
        commands.append([*compose, "down"])
    return commands


def inspect(kind):
    ids = subprocess.check_output(
        ["docker", kind, "ls", "-q", *(["-a"] if kind == "container" else [])], text=True
    ).split()
    if not ids:
        return []
    return json.loads(subprocess.check_output(["docker", kind, "inspect", *ids], text=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="show the shutdown commands without running them"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    commands = shutdown_commands(inspect("container"), inspect("network"), root)
    if not commands:
        print("No Compose deployments found for this checkout.")
        return
    for command in commands:
        print("+ " + shlex.join(command), flush=True)
        if not args.dry_run:
            subprocess.run(command, check=True)
    if not args.dry_run:
        print("Checkout deployments stopped. Data volumes retained.")


if __name__ == "__main__":
    main()
