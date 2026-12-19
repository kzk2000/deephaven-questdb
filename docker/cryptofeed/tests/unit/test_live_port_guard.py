"""The integration / simulation tests refuse the live stack's ports (audit 2026-12-19, A17)."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from tests.conftest import refuses_live_target  # noqa: E402


def test_live_ports_are_refused_unless_allowed():
    for port in (8812, 9000, 9009, 9010):
        assert "disposable" in refuses_live_target("localhost", port, allow="0")
    assert refuses_live_target("127.0.0.1", 9000, allow="1") is None
    assert refuses_live_target("localhost", 39000, allow="0") is None
    assert refuses_live_target("db.example.org", 9000, allow="0") is None


def test_default_is_refusal(monkeypatch):
    monkeypatch.delenv("QDB_TEST_ALLOW_DEFAULT_PORTS", raising=False)
    assert refuses_live_target("localhost", 9000)
    monkeypatch.setenv("QDB_TEST_ALLOW_DEFAULT_PORTS", "1")
    assert refuses_live_target("localhost", 9000) is None
