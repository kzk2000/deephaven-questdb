"""QuestDB credentials for notebooks in a per-user Deephaven server.

The portal starts each user's server with QDB_TOKEN_FILE pointing at a bearer token it
rewrites before expiry; QDB_TOKEN works too. ``conf()`` appends the current token to a QuestDB
connection string, so call it at connect time (every reconnect picks up a refreshed token):

    db = questdb.connect(qdb_auth.conf("ws::addr=questdb:9010;"))

Without either variable (single-user mode, QuestDB without access control) the string is
returned unchanged.
"""

import os


def host():
    """QuestDB host: QDB_HOST (the portal sets it in user containers), else the compose name."""
    return os.environ.get("QDB_HOST") or "questdb"


def token():
    path = os.environ.get("QDB_TOKEN_FILE")
    if path:
        try:
            with open(path) as f:
                t = f.read().strip()
            if t:
                return t
        except OSError:
            pass
    return os.environ.get("QDB_TOKEN") or None


def conf(base):
    t = token()
    if not t or "token=" in base or "username=" in base:
        return base
    return base + ("" if base.endswith(";") else ";") + f"token={t};"
