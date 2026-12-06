"""Tools: the tables the user may read and read-only SQL, with the user's own QuestDB token."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from tools import ToolError, tool

# A pre-filter for questdb_query (first keyword, no ';'), not the security boundary: QuestDB's own
# grants for the user's token decide what is readable, and only service accounts hold `insert`.
READ_ONLY_SQL = re.compile(
    r"^\s*(select|with|show|explain|describe|tables\s*\(|table_columns\s*\(|"
    r"table_partitions\s*\(|materialized_views\s*\(|wal_tables\s*\()",
    re.I,
)


def strip_sql_comments(sql):
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    return re.sub(r"--[^\n]*", " ", sql).strip()


class QuestDb:
    """QuestDB REST (/exec) as a user: the portal mints the same short-lived token the user's
    server holds, so QuestDB's grants decide what the query may read."""

    def __init__(self, cfg, mint):
        self.base = f"http://{cfg.questdb_host}:9000"
        self.cfg, self.mint = cfg, mint

    def query(self, user, sql, limit=100, timeout=30):
        token, _ = self.mint(self.cfg.jwt_secret, user.name, user.groups, 120)
        params = urllib.parse.urlencode({"query": sql, "limit": f"0,{int(limit)}", "count": "true"})
        req = urllib.request.Request(
            f"{self.base}/exec?{params}", headers={"Authorization": f"Bearer {token}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
                return {"error": body.get("error") or str(body), "position": body.get("position")}
            except ValueError:
                return {"error": f"HTTP {e.code}"}
        except OSError as e:
            return {"error": f"QuestDB unreachable: {e}"}


def fmt_rows(res, max_width=40):
    cols = [c["name"] for c in res.get("columns") or []]
    rows = res.get("dataset") or []

    def cell(v):
        s = json.dumps(v) if isinstance(v, (list, dict)) else ("" if v is None else str(v))
        return s if len(s) <= max_width else s[: max_width - 1] + "…"

    table = [cols] + [[cell(v) for v in r] for r in rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(cols))]
    lines = ["  ".join(v.ljust(widths[i]) for i, v in enumerate(r)).rstrip() for r in table]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(lines)


@tool(
    "questdb_tables",
    "QuestDB tables and views you may read (your grants), with their columns.",
    read_only=True,
    idempotent=True,
)
def _questdb_tables(ctx, args):
    u = ctx.user_obj
    q = ctx.app.questdb
    res = q.query(
        u,
        "SELECT table_name, designatedTimestamp, partitionBy FROM tables() ORDER BY table_name",
        limit=500,
    )
    if res.get("error"):
        raise ToolError(f"QuestDB: {res['error']}")
    out = []
    for name, ts, part in res.get("dataset") or []:
        probe = q.query(u, f'SELECT * FROM "{name}" LIMIT 0', limit=1)
        if probe.get("error"):
            continue  # not granted
        cols = ", ".join(f"{c['name']} {c['type']}" for c in probe.get("columns") or [])
        out.append({"table": name, "timestamp": ts, "partition_by": part, "columns": cols})
    if not out:
        return {"text": "You may read no QuestDB table.", "data": {"tables": []}}
    return {
        "text": "\n".join(
            f"{t['table']} (ts {t['timestamp']}, {t['partition_by']}): {t['columns']}" for t in out
        ),
        "data": {"tables": out},
    }


@tool(
    "questdb_query",
    "Run a read-only SQL query (SELECT / WITH / SHOW / EXPLAIN / DESCRIBE, QuestDB dialect: "
    "SAMPLE BY, LATEST ON, ...) on QuestDB as the user; returns up to `limit` rows.",
    {
        "sql": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
    },
    ["sql"],
    read_only=True,
    idempotent=True,
)
def _questdb_query(ctx, args):
    sql = strip_sql_comments(args["sql"]).rstrip(";").strip()
    if not READ_ONLY_SQL.match(sql) or ";" in sql:
        raise ToolError("only one read-only statement (SELECT, WITH, SHOW, EXPLAIN, DESCRIBE)")
    res = ctx.app.questdb.query(ctx.user_obj, sql, limit=args.get("limit") or 100)
    if res.get("error"):
        raise ToolError(f"QuestDB: {res['error']}")
    n = len(res.get("dataset") or [])
    total = res.get("count", n)
    return {"text": fmt_rows(res) + f"\n({n} of {total} rows)", "data": {"rows": n, "count": total}}
