"""
Unit tests for the OKX port-443 feed. The pure part runs anywhere; the class test needs
cryptofeed (Python 3.13) and is skipped when it is not installed.
"""

import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

import okx_ws  # noqa: E402
import perps  # noqa: E402


@dataclass
class _Endpoint:
    address: str
    channel_filter: tuple = ()


def test_port_443_drops_only_the_retiring_port():
    eps = [_Endpoint("wss://ws.okx.com:8443/ws/v5/public", ("books",))]
    out = okx_ws.port_443(eps)
    assert out == [_Endpoint("wss://ws.okx.com/ws/v5/public", ("books",))]
    assert eps[0].address.endswith(":8443/ws/v5/public")  # input untouched


def test_okx_venue_uses_the_port_443_feed():
    assert perps.VENUES["okx"].feed_factory == "okx_ws:okx_feed_class"


def test_feed_class_connects_without_port_8443():
    pytest.importorskip("cryptofeed")
    cls = okx_ws.okx_feed_class()
    addresses = [ep.address for ep in cls.websocket_endpoints]
    assert addresses == [
        "wss://ws.okx.com/ws/v5/public",
        "wss://ws.okx.com/ws/v5/business",
    ]
    assert cls.id == "OKX"
