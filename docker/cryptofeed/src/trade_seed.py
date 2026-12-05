"""Seeding the writer's replay guard from QuestDB: the SQL for the newest trade ids and the log
lines about where a bound truncated the window. Pure functions (QuestDBWriter.seed_seen_trades
runs them)."""


def seed_query(hours, limit, exchanges, per_key):
    """The newest ids (replays are of recent trades) of this process's venues, at most `per_key`
    per (exchange, symbol) within `hours`, newest first, at most `limit` rows."""
    only = ""
    if exchanges:
        only = (
            " AND exchange IN ("
            + ",".join("'" + e.replace("'", "''") + "'" for e in exchanges)
            + ")"
        )
    return (
        "SELECT exchange, symbol, trade_id, cast(timestamp AS LONG) FROM ("
        "SELECT exchange, symbol, trade_id, timestamp, row_number() OVER "
        "(PARTITION BY exchange, symbol ORDER BY timestamp DESC) AS rn FROM trades "
        f"WHERE timestamp > dateadd('h', -{int(hours)}, now()){only}) "
        f"WHERE rn <= {int(per_key)} ORDER BY timestamp DESC LIMIT {int(limit)}"
    )


def report_seed_window(rows, hours, limit, per_key, now_ns):
    """Log where seeding was truncated and the window the replay guard then covers."""
    if not rows or len(rows[0]) < 4:
        return
    oldest = {}  # (exchange, symbol) -> [count, oldest timestamp ns]
    for ex, sym, _id, ts in rows:
        entry = oldest.setdefault((ex, sym), [0, ts])
        entry[0] += 1
        entry[1] = min(entry[1], ts)
    if len(rows) >= limit:
        # the global cap cut the newest-first list: the oldest row bounds every key
        window = (now_ns - min(v[1] for v in oldest.values())) / 3.6e12
        print(
            f"WARNING: replay guard seeded {len(rows)} ids, the cap (QUESTDB_SEEN_TRADES / "
            f"limit={limit}) truncated it: it covers the last {window:.2f} h, not {hours} h",
            flush=True,
        )
        return
    cut = {k: v for k, v in oldest.items() if v[0] >= per_key}
    if cut:
        window = (now_ns - max(v[1] for v in cut.values())) / 3.6e12
        print(
            f"replay guard: {len(cut)} of {len(oldest)} symbols hold more than {per_key} "
            f"trades in {hours} h; for them it covers the newest {per_key} ids (shortest "
            f"window {window:.2f} h), the other symbols the full {hours} h",
            flush=True,
        )
