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


def headers():
    """HTTP headers for QuestDB's REST API (/exec)."""
    t = token()
    return {"Authorization": f"Bearer {t}"} if t else {}


def symbol_filter(values, column="symbol"):
    """`WHERE` clause for push subscriptions: only rows whose SYMBOL column is one of `values`
    (QuestDB filters before sending). None/empty -> "" (all rows).

    Python subscribers build the statement text
    here; the Java path (qdb_java) passes the symbols to the plugin's `QuestDb.symbolFilter`,
    which builds the same clause in Java because the plugin writes the statement itself and
    re-issues it on every resubscribe. Keep the two in step when the clause changes."""
    if not values:
        return ""
    if isinstance(values, str):
        values = [values]
    col = '"' + column.replace('"', '""') + '"'
    vals = ",".join("'" + str(v).replace("'", "''") + "'" for v in values)
    return f" WHERE {col} IN ({vals})"
