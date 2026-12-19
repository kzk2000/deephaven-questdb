"""
Guards against dependency-pin drift between constraints.txt, pyproject.toml and the Dockerfiles.
No server needed.
"""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _pins(path: Path) -> dict:
    """name -> version for the `name==version` lines of a constraints file."""
    out = {}
    for line in path.read_text().splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s#]+)", line.strip())
        if m:
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


def _extra(name: str) -> dict:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    out = {}
    for dep in data["project"]["optional-dependencies"][name]:
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==(.+)$", dep)
        if m:
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


def test_deephaven_extra_matches_constraints():
    pins = _pins(ROOT / "docker/deephaven/constraints.txt")
    for name, version in _extra("deephaven").items():
        assert pins.get(name) == version, (
            f"{name}: pyproject {version} vs constraints {pins.get(name)}"
        )


def test_deephaven_image_uses_constraints_and_a_pinned_base():
    dh = (ROOT / "docker/deephaven/Dockerfile").read_text()
    # the base image is pinned in an ARG (overridable at build time) and FROM uses that ARG
    assert re.search(r"^ARG DEEPHAVEN_IMAGE=ghcr\.io/deephaven/server-ui:\d+\.\d+$", dh, re.M)
    assert re.search(r"^FROM \$\{DEEPHAVEN_IMAGE\}", dh, re.M)
    assert "-c /tmp/constraints.txt" in dh
