"""
Guards against dependency-pin drift: the Python packages that the Makefile, CI, the e2e scripts and scripts/ install
by `name==version` must carry one version each, and the Deephaven image must use its constraints file and a pinned
base. No server needed.
"""

import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PINNED = ("questdb", "pyarrow", "PyYAML", "pydeephaven", "numpy", "pytest")


def _files():
    yield ROOT / "Makefile"
    yield from (ROOT / ".github/workflows").glob("*.yml")
    yield from (ROOT / "docker/e2e").glob("*.sh")
    yield from (ROOT / "scripts").glob("*")


def test_one_version_per_pinned_package():
    seen = defaultdict(lambda: defaultdict(set))
    for path in _files():
        if not path.is_file():
            continue
        for name, version in re.findall(
            rf"\b({'|'.join(PINNED)})==(\d[\w.]*)", path.read_text(errors="replace")
        ):
            seen[name.lower()][version].add(path.name)
    assert seen, "no pins found: the scan paths are wrong"
    for name, versions in seen.items():
        assert len(versions) == 1, f"{name} is pinned to several versions: {dict(versions)}"


def test_deephaven_image_uses_constraints_and_a_pinned_base():
    dh = (ROOT / "docker/deephaven/Dockerfile").read_text()
    # the base image is pinned in an ARG (overridable at build time) and FROM uses that ARG
    assert re.search(r"^ARG DEEPHAVEN_IMAGE=ghcr\.io/deephaven/server-ui:\d+\.\d+$", dh, re.M)
    assert re.search(r"^FROM \$\{DEEPHAVEN_IMAGE\}", dh, re.M)
    assert "-c /tmp/constraints.txt" in dh


def test_third_party_images_are_pinned_by_digest():
    """Images pulled from a registry carry `tag@sha256:...` (the tag stays for people); locally built ones do not."""
    local = ("qdb-portal:", "deephaven-qdb:", "questdb-pubsub:", "questdb-ingest:")
    seen = 0
    for path in ROOT.glob("docker-compose*.yml"):
        for image in re.findall(r"^\s+image:\s*(\S+)\s*$", path.read_text(), re.M):
            if image.startswith(local) or "${" in image:
                continue
            seen += 1
            assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image), (
                f"{path.name}: {image}"
            )
    assert seen >= 5, "no third-party images found: the scan is wrong"
