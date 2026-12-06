"""Use a published app's live tables in your own notebook (multi-tenant mode).

    from qdb_apps import published
    desk = published("btc-desk", "positions")          # ticking, kept in sync over Barrage
    snap = published("btc-desk", "positions", live=False)  # one snapshot

The portal checks that the app is shared with you (your server's QuestDB token identifies you)
and returns how to reach the app's server; the table is then subscribed to directly. Only tables
can be consumed this way; figures and ui components are opened from the app's page in the portal.
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request

import qdb_auth

PORTAL_URL = os.environ.get("QDB_PORTAL_URL", "http://portal:8080")
PSK_AUTH = "io.deephaven.authentication.psk.PskAuthenticationHandler"
_sessions = {}  # app -> (psk, BarrageSession)


def info(app):
    """What the portal knows about a published app you may view: state, fields, connection."""
    token = qdb_auth.token()
    if not token:
        raise RuntimeError(
            "no server token (QDB_TOKEN_FILE): published apps need multi-tenant mode"
        )
    req = urllib.request.Request(
        f"{PORTAL_URL}/internal/apps/connect?app={urllib.parse.quote(app)}",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error")
        except ValueError:
            msg = e.reason
        raise RuntimeError(f"published app {app!r}: {msg}") from None


def _session(app, meta):
    from deephaven.barrage import barrage_session

    cached = _sessions.get(app)
    if cached and cached[0] == meta["psk"]:
        return cached[1]
    s = barrage_session(
        host=meta["host"], port=meta["port"], auth_type=PSK_AUTH, auth_token=meta["psk"]
    )
    _sessions[app] = (meta["psk"], s)
    return s


def published(app, field, live=True):
    """A table of a published app: subscribed (ticking) or, with live=False, a snapshot."""
    meta = info(app)
    if meta["fields"] and field not in meta["fields"]:
        raise KeyError(f"{app} shows {', '.join(meta['fields'])}; no {field!r}")
    s = _session(app, meta)
    ticket = f"a/{meta['app_id']}/f/{field}".encode()
    return s.subscribe(ticket=ticket) if live else s.snapshot(ticket=ticket)
