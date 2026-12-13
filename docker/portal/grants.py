"""QuestDB grants for published apps: an app gets its own identity (`app-<name>`), never the owner's token.

The app's token carries the single group `app-<name>`; the portal writes `group:app-<name> select <t>`
lines into a generated grants file (QuestDB reads it next to `conf/acl.conf`, hot reload). The tables
are the ones the publisher declared (or, without a declaration, the ones the notebook source names),
intersected with what the owner may select: an app can never read more than its owner, and in
practice reads only what it uses. Pure logic, tested in `test/test_security.py` (`AppScopeTest`).
"""

import re

# Used to recognise table names in a notebook when the owner has `select *` and nothing was declared.
KNOWN_TABLES = (
    "trades",
    "orderbooks",
    "orderbooks_1s",
    "bbo",
    "perps_liquidity",
    "perps_liquidity_1m",
    "perps_trades_10s",
    "spot_trades_10s",
    "ingest_stats",
    "ingest_health",
)
TABLE_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def app_group(name, gen=0):
    """The QuestDB group of an app. `gen` (the app's creation stamp) makes a re-published name a new
    group, so a token of a deleted app never reads the new app's tables (0 = apps from before it)."""
    return f"app-{name}.g{gen}" if gen else f"app-{name}"


def parse(text):
    """subject -> [(permission, object)] from a grants file (same syntax as qdb.acl.Grants)."""
    out = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        t = line.split(None, 2)
        if len(t) < 2:
            continue
        obj = re.sub(r"\s+", "", t[2]).lower() if len(t) > 2 else ""
        out.setdefault(t[0].lower(), []).append((t[1].lower(), obj))
    return out


def owner_select(grants, user, groups):
    """What the owner may read: (all_tables, {table: None | set(columns)})."""
    allowed, everything = {}, False
    subjects = ["*", f"user:{user.lower()}", *(f"group:{g.lower()}" for g in groups)]
    for s in subjects:
        for perm, obj in grants.get(s, ()):
            if perm == "admin" or (perm == "select" and obj == "*"):
                everything = True
            elif perm == "select":
                t, _, cols = obj.partition("(")
                if not cols:
                    allowed[t] = None
                elif allowed.get(t, set()) is not None:
                    allowed.setdefault(t, set()).update(c for c in cols.rstrip(")").split(",") if c)
    return everything, allowed


def detect_tables(sources, everything, allowed):
    """Table names the notebook text mentions, among the ones the owner could grant."""
    words = set()
    for s in sources:
        words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", s.lower()))
    return sorted(words & (set(KNOWN_TABLES) if everything else set(allowed)))


def app_lines(name, tables, everything, allowed, gen=0):
    """Grant lines for `app-<name>`: each table at most as wide as the owner's grant.
    Raises ValueError for a table the owner may not read."""
    g = app_group(name, gen)
    lines = []
    for t in sorted(set(tables)):
        if not TABLE_RE.fullmatch(t):
            raise ValueError(f"{t!r} is not a table name")
        if everything or allowed.get(t, 0) is None:
            lines.append(f"group:{g} select {t}")
        elif t in allowed:
            lines.append(f"group:{g} select {t}({', '.join(sorted(allowed[t]))})")
        else:
            raise ValueError(f"you may not read {t}, so an app of yours cannot either")
    return lines
