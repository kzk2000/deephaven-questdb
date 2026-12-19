"""
cryptofeed's OKX feed on WebSocket port 443.

cryptofeed 3.0.1 connects to `wss://ws.okx.com:8443/ws/v5/...`. OKX answers every connection
there with the notice "WebSocket port 8443 will be retired soon. Please migrate to port 443."
(code 64010), which cryptofeed logs as an unhandled event. The endpoints are the same hosts and
paths without the port, so the subclass only rewrites the class's endpoint list.

    from okx_ws import okx_feed_class
    feed_class = okx_feed_class()          # a cryptofeed OKX subclass

Written against cryptofeed 3.0.1 (`OKX.websocket_endpoints`); tests/unit/test_okx_ws.py fails on
an upgrade if that moved.

This module is a derived work of cryptofeed (subclass and adapted code), Copyright (C) 2017-2026
Bryant Moscon, AGPL-3.0-or-later with the section 7(b) attribution term:

    "This product includes software developed by Bryant Moscon (https://github.com/bmoscon/cryptofeed)"

See docker/cryptofeed/NOTICE.
"""

import dataclasses


def port_443(endpoints):
    """The same endpoints with OKX's retiring `:8443` removed from the address."""
    return [dataclasses.replace(ep, address=ep.address.replace(":8443", "")) for ep in endpoints]


def okx_feed_class():
    """The OKX feed class on port 443 (imports cryptofeed lazily)."""
    from cryptofeed.exchanges.okx import OKX

    class OKX443(OKX):
        websocket_endpoints = port_443(OKX.websocket_endpoints)

    return OKX443
