"""
Create or bring up to date every QuestDB table and view the stack uses (trades, orderbooks, bbo,
perps_liquidity, ingest_stats and the materialized views), with TTLs. Idempotent.
This is the reference the Rust ingest's table definitions are compared with (tests/reference/README.md):
python tests/reference/init_questdb_tables.py [host]
"""

import os
import re
import sys
import time

import liquidity
from rest_sql import rest_sql

# Retention: every table and materialized view without a policy of its own keeps 3 days (QuestDB
# drops older hourly partitions). Own policies: orderbooks 1 HOURS (orderbooks_1s keeps the
# downsampled history), bbo 1 DAYS, perps_trades_10s 2 DAYS, ingest_stats 30 DAYS.
RETENTION = os.environ.get("QUESTDB_RETENTION", "3 DAYS")

# Partition size of every table and materialized view, fixed at CREATE: QuestDB cannot change it
# later (an existing table keeps its own; init only warns, see warn_partitions). QuestDB 10.3.0
# adds 5, 10, 15, 20 and 30 MINUTES (a 10.2.0 server cannot write such a table). A TTL must be a
# whole number of partitions; its smallest unit is 1 HOUR, so every TTL fits a minute partition.
# Override per table: QUESTDB_PARTITIONS="orderbooks=5 MINUTES,bbo=15 MINUTES".
DEFAULT_PARTITIONS = {
    "trades": "HOUR",
    # 5 MINUTES (2026-12-14 A/B, docs/performance.md): TTL 1 HOUR then keeps 12-13 partitions,
    # ~1 h 05 of books instead of up to 2 h, and TTL drops 5 min at a time instead of a whole hour;
    # write amp, CPU and latency were the same as HOUR
    "orderbooks": "5 MINUTES",
    "bbo": "HOUR",
    "perps_liquidity": "HOUR",
    "ingest_stats": "DAY",
    "orderbooks_1s": "HOUR",
    "perps_liquidity_1m": "HOUR",
    "perps_trades_10s": "HOUR",
}
_PARTITION_UNITS = ("HOUR", "DAY", "WEEK", "MONTH", "YEAR")
_PARTITION_MINUTES = (5, 10, 15, 20, 30)
_MINUTES_RE = re.compile(r"^(\d+)\s*MINUTES?$")


def normalize_partition(value):
    """'hour' -> 'HOUR', '5 minute' / '5MINUTES' -> '5 MINUTES' (QuestDB's own spelling in
    tables()); ValueError for anything QuestDB 10.3.0 does not accept for a WAL table."""
    text = " ".join(str(value).strip().upper().split())
    if text in _PARTITION_UNITS:
        return text
    m = _MINUTES_RE.match(text)
    if m and int(m.group(1)) in _PARTITION_MINUTES:
        return f"{int(m.group(1))} MINUTES"
    raise ValueError(
        f"unsupported partition size {value!r}: HOUR, DAY, WEEK, MONTH, YEAR or "
        f"{', '.join(map(str, _PARTITION_MINUTES))} MINUTES"
    )


def parse_partitions(spec):
    """'orderbooks=5 MINUTES, bbo=HOUR' -> {'orderbooks': '5 MINUTES', 'bbo': 'HOUR'}."""
    out = {}
    for part in (spec or "").split(","):
        if not part.strip():
            continue
        table, sep, size = part.partition("=")
        table = table.strip()
        if not sep or table not in DEFAULT_PARTITIONS:
            raise ValueError(
                f"QUESTDB_PARTITIONS entry {part.strip()!r}: expected <table>=<size>, "
                f"table one of {', '.join(DEFAULT_PARTITIONS)}"
            )
        out[table] = normalize_partition(size)
    return out


PARTITIONS = {**DEFAULT_PARTITIONS, **parse_partitions(os.environ.get("QUESTDB_PARTITIONS"))}


def partition_by(table):
    """The PARTITION BY clause value of a table or view of this stack."""
    return PARTITIONS[table]


_TTL_HOURS = {"HOUR": 1, "DAY": 24, "WEEK": 24 * 7}


def ttl_fits_partition(ttl, partition):
    """Whether QuestDB accepts TTL `ttl` ('3 DAYS') on a table partitioned by `partition`: the TTL
    must be a whole number of partitions (PartitionBy.validateTtlGranularity)."""
    n, unit = ttl.split()
    n, unit = int(n), unit.upper().rstrip("S")
    partition = normalize_partition(partition)
    if partition == "HOUR" or partition.endswith("MINUTES"):
        return True  # the smallest TTL unit is 1 HOUR, a whole number of any of these
    if unit in ("MONTH", "YEAR"):
        months = n * (12 if unit == "YEAR" else 1)
        return partition != "YEAR" or months % 12 == 0
    hours = n * _TTL_HOURS[unit]
    if partition in ("MONTH", "YEAR"):
        return False
    return hours % _TTL_HOURS[partition] == 0


# Idempotent trades: a replayed trade (Coinbase re-sends its last match on every subscribe, a
# restart or a QWP reconnect replay) overwrites itself instead of adding a row. The trade id
# must be part of the key: thousands of timestamps hold several distinct trades. A NULL id
# would collapse distinct trades, so the writer always sends one (see questdb_writer.py).
TRADES_DEDUP_KEYS = ("timestamp", "exchange", "symbol", "trade_id")
TRADES_DEDUP_SQL = f"ALTER TABLE trades DEDUP ENABLE UPSERT KEYS({', '.join(TRADES_DEDUP_KEYS)})"
# orderbooks / bbo: a QWP frame sent twice (the client's reconnect replay after a QuestDB
# restart, the store-and-forward replay after a writer crash) repeats the same bytes, i.e. the
# same writer stamp, and collapses. receipt_timestamp is in the key so rows sharing a stamp
# (opt-in server stamps: one per frame) are never merged.
BOOKS_DEDUP_KEYS = ("timestamp", "exchange", "symbol", "receipt_timestamp")

# Columns that make spot and derivatives comparable. `size` is always base coin; these keep what
# the venue sent and how to convert it (see perps.py). Spot rows: contract_size 1, size_unit BASE,
# contract_type spot, notional_usd = price x size.
TRADES_EXTRA_COLUMNS = (
    ("size_native", "DOUBLE"),
    ("size_unit", "SYMBOL CAPACITY 16 CACHE"),
    ("contract_size", "DOUBLE"),
    ("contract_type", "SYMBOL CAPACITY 16 CACHE"),
    ("notional_usd", "DOUBLE"),
    # the designated `timestamp` is the shared writer's stamp (commit order); these are the
    # venue's own time and the time cryptofeed received the row (see INGEST.md, "which timestamp")
    ("exchange_timestamp", "TIMESTAMP_NS"),
    ("receipt_timestamp", "TIMESTAMP_NS"),
)


# perps_liquidity: designated timestamp = the shared writer's stamp like trades / orderbooks /
# bbo (it was the venue's book time); receipt of the newest book update the row was computed
# from, and the venue's time, as separate columns (added to existing tables by init)
LIQUIDITY_EXTRA_COLUMNS = (
    ("exchange_timestamp", "TIMESTAMP_NS"),
    ("receipt_timestamp", "TIMESTAMP_NS"),
)


def _liquidity_ddl():
    """CREATE TABLE for the per-second order book liquidity metrics (see perps.py)."""
    columns = [
        "timestamp TIMESTAMP_NS",
        "exchange SYMBOL CAPACITY 256 CACHE",
        "symbol SYMBOL CAPACITY 256 CACHE",
        "contract_type SYMBOL CAPACITY 16 CACHE",
    ]
    columns += [f"{name} LONG" for name in liquidity.LIQUIDITY_LONG_COLUMNS]
    columns += [f"{name} DOUBLE" for name in liquidity.LIQUIDITY_DOUBLE_COLUMNS]
    columns += [f"{name} {typ}" for name, typ in LIQUIDITY_EXTRA_COLUMNS]
    body = ",\n        ".join(columns)
    return (
        f"CREATE TABLE IF NOT EXISTS perps_liquidity (\n        {body}\n"
        f") TIMESTAMP(timestamp) PARTITION BY {partition_by('perps_liquidity')} WAL"
    )


def _liquidity_1m_view_ddl():
    """1-minute averages of every liquidity metric; reach is the worst (minimum) coverage."""
    avg = [
        f"avg({c}) AS {c}"
        for c in liquidity.LIQUIDITY_DOUBLE_COLUMNS
        if not c.endswith("reach_bps")
    ]
    reach = [f"min({c}) AS {c}" for c in ("bid_reach_bps", "ask_reach_bps")]
    spread = ["min(spread_bps) AS spread_bps_min", "max(spread_bps) AS spread_bps_max"]
    select = ",\n        ".join(avg + reach + spread + ["count() AS samples"])
    return (
        "CREATE MATERIALIZED VIEW IF NOT EXISTS perps_liquidity_1m AS (\n"
        f"    SELECT timestamp, exchange, symbol,\n        {select}\n"
        f"    FROM perps_liquidity\n    SAMPLE BY 1m\n) PARTITION BY {partition_by('perps_liquidity_1m')}"
        f" TTL {RETENTION}"
    )


PERPS_LIQUIDITY_DDL = _liquidity_ddl()
PERPS_LIQUIDITY_TTL_SQL = f"ALTER TABLE perps_liquidity SET TTL {RETENTION}"
PERPS_LIQUIDITY_1M_TTL_SQL = f"ALTER MATERIALIZED VIEW perps_liquidity_1m SET TTL {RETENTION}"
PERPS_LIQUIDITY_1M_DDL = _liquidity_1m_view_ddl()


def _perps_trades_view_ddl(name, interval):
    """OHLC, volume, USD notional, buy/sell notional and trade count of the perps trades."""
    return f"""
    CREATE MATERIALIZED VIEW IF NOT EXISTS {name} AS (
    SELECT timestamp, exchange, symbol,
        first(price) AS open, max(price) AS high, min(price) AS low, last(price) AS close,
        sum(size) AS volume_base,
        sum(notional_usd) AS notional_usd,
        sum(CASE WHEN side = 'buy' THEN notional_usd ELSE 0.0 END) AS buy_notional_usd,
        sum(CASE WHEN side = 'sell' THEN notional_usd ELSE 0.0 END) AS sell_notional_usd,
        count() AS trades
    FROM trades
    WHERE contract_type <> 'spot'
    SAMPLE BY {interval}
    ) PARTITION BY {partition_by(name)}
"""


# 10 s buckets: the dashboard's rolling 1m/5m/15m volume windows and its price/volume series
# are sums over these. Refreshed per closed bucket (ensure_period_refresh); the dashboard adds
# the newest three buckets from raw trades, so the browser never holds raw trades
PERPS_TRADES_10S_DDL = _perps_trades_view_ddl("perps_trades_10s", "10s")
PERPS_TRADES_10S_TTL_SQL = "ALTER MATERIALIZED VIEW perps_trades_10s SET TTL 2 DAYS"


# ---------------------------------------------------------------------------------------------
# Idempotent changes. Every ALTER (also a no-op SET TTL, DEDUP ENABLE, ADD COLUMN IF NOT EXISTS)
# bumps the table's metadata version, which ends every push subscription on it (qdb.pubsub) and
# makes live readers resnapshot. init runs at each container start and in the test suite, so it
# reads the current state first and only alters what actually differs.
# ---------------------------------------------------------------------------------------------

_TTL_RE = re.compile(
    r"^ALTER\s+(TABLE|MATERIALIZED\s+VIEW)\s+(\w+)\s+SET\s+TTL\s+(\d+)\s+(HOUR|DAY|WEEK|MONTH|YEAR)S?$",
    re.IGNORECASE,
)


def parse_ttl_sql(sql):
    """'ALTER TABLE t SET TTL 3 DAYS' -> ('t', 3, 'DAY'), or None."""
    m = _TTL_RE.match(sql.strip().rstrip(";"))
    return (m.group(2), int(m.group(3)), m.group(4).upper()) if m else None


def ttl_differs(current, value, unit):
    """current: (ttlValue, ttlUnit) from tables(), or None when unknown (then alter)."""
    return current is None or (current[0], str(current[1]).upper().rstrip("S")) != (value, unit)


def missing_columns(existing, wanted):
    """wanted: (name, type) pairs; existing: iterable of column names."""
    have = set(existing)
    return [(name, typ) for name, typ in wanted if name not in have]


def dedup_differs(table_columns_rows, keys):
    """table_columns_rows: (column, upsertKey) pairs; True unless the key set equals `keys`."""
    return {c for c, k in table_columns_rows if k} != set(keys)


def _rows(host, http_port, sql):
    res = execute_sql(host, http_port, sql)
    return (res or {}).get("dataset") if res and "error" not in res else None


def wait_applied(host, http_port, table, timeout=10.0):
    """Block until the WAL has applied every transaction of `table` (writerTxn == sequencerTxn).

    table_columns() and tables() show the *applied* state, so reading them right after an
    ALTER (also one from an earlier run) would make us ALTER again for nothing, and every
    ALTER ends the push subscriptions on the table. Returns False when it did not settle."""
    deadline = time.monotonic() + timeout
    while True:
        rows = _rows(
            host,
            http_port,
            f"SELECT writerTxn, sequencerTxn FROM wal_tables() WHERE name = '{table}'",
        )
        if not rows or rows[0][0] == rows[0][1]:  # unknown / not a WAL table: nothing to wait for
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def ensure_ttl(host, http_port, sql):
    """Run an ALTER ... SET TTL statement only if the table's TTL differs. Returns a result dict."""
    parsed = parse_ttl_sql(sql)
    if parsed is None:
        return execute_sql(host, http_port, sql)
    table, value, unit = parsed
    wait_applied(host, http_port, table)
    rows = _rows(
        host, http_port, f"SELECT ttlValue, ttlUnit FROM tables() WHERE table_name = '{table}'"
    )
    current = tuple(rows[0]) if rows else None
    if not ttl_differs(current, value, unit):
        return {"ddl": "OK", "unchanged": True}
    return execute_sql(host, http_port, sql)


# View -> (period seconds, delay seconds). A period view writes a bucket when its period has closed
# and `delay` has passed; the delay keeps it from writing a bucket that stragglers would reopen
# (without one ~1% of the seconds of orderbooks_1s lacked their last few rows: commits land up to
# ~100 ms after the row's timestamp). A row committed LATER than that is still merged: QuestDB 10.2.0
# (throwaway container, checked) re-refreshes the closed bucket within seconds of the commit, also
# for a bucket minutes old and a row that arrives out of order (sum and count both updated), and
# an explicit REFRESH ... INCREMENTAL / RANGE changes nothing afterwards. So a store-and-forward
# replay of trades after a long outage still lands in perps_trades_10s (the rewrite is of one
# small bucket); orderbooks and bbo rows are server-stamped, so a replay is stamped with the
# present and never reopens an old bucket of orderbooks_1s. orderbooks_1s: whole 5 s periods
# (delay must be shorter than the period) and the view lags 6 s behind; perps_trades_10s: 10 s
# buckets, 2 s delay (the dashboard reads the newest 3 buckets from raw trades).
PERIOD_REFRESH = {"orderbooks_1s": (5, 1), "perps_trades_10s": (10, 2)}
PERIOD_REFRESH_SQL = (
    "ALTER MATERIALIZED VIEW {view} SET REFRESH IMMEDIATE PERIOD (LENGTH {length}s DELAY {delay}s)"
)


def period_differs(rows, length, delay):
    """rows: [[refresh_type, period_length, period_delay]] from materialized_views() (seconds).
    True when the view is not 'immediate' with exactly this period and delay (period_length 0 =
    the default: refresh on every base commit). No row (unknown view / no answer) -> False."""
    if not rows:
        return False
    refresh_type, period_length, period_delay = rows[0][0], rows[0][1], rows[0][2]
    return not (
        str(refresh_type).lower() == "immediate"
        and (period_length or 0) == length
        and (period_delay or 0) == delay
    )


def ensure_period_refresh(host, http_port, view):
    """REFRESH IMMEDIATE PERIOD: the view is written once per closed period instead of rewriting
    the open bucket on every base commit (write amplification 1,200+ -> ~1 on orderbooks_1s).
    Readers needing the open bucket read it from the base table. ALTERs only when the view's
    refresh differs (every ALTER ends push subscriptions on it)."""
    length, delay = PERIOD_REFRESH[view]
    rows = _rows(
        host,
        http_port,
        "SELECT refresh_type, period_length, period_delay FROM materialized_views() "
        f"WHERE view_name = '{view}'",
    )
    if not period_differs(rows, length, delay):
        return {"ddl": "OK", "unchanged": True}
    return execute_sql(
        host, http_port, PERIOD_REFRESH_SQL.format(view=view, length=length, delay=delay)
    )


# Views that are no longer created. Dropped on databases that still have them (IF EXISTS: a no-op
# when absent). Dropping a view is not an ALTER of its base table: push subscriptions on `trades`
# keep running (checked on QuestDB 10.2.0 with the pub/sub plugin).
RETIRED_VIEWS = ("spot_trades_10s",)


def drop_retired_views(host, http_port):
    for view in RETIRED_VIEWS:
        execute_sql(host, http_port, f"DROP MATERIALIZED VIEW IF EXISTS {view}")


def ensure_trades_table(host, http_port, table="trades", partition=None):
    """Create `table` with the trades schema and bring it up to date; no ALTER when nothing differs.
    `table` is a parameter so tests can run this against a throwaway test_* table; `partition`
    defaults to the trades table's (PARTITIONS)."""
    partition = normalize_partition(partition or partition_by("trades"))
    ddl = f"""
        CREATE TABLE IF NOT EXISTS {table} (
            timestamp TIMESTAMP_NS,
            exchange SYMBOL CAPACITY 256 CACHE,
            symbol SYMBOL CAPACITY 256 CACHE,
            price DOUBLE,
            size DOUBLE,
            side SYMBOL CAPACITY 256 CACHE,
            trade_id VARCHAR,
            size_native DOUBLE,
            size_unit SYMBOL CAPACITY 16 CACHE,
            contract_size DOUBLE,
            contract_type SYMBOL CAPACITY 16 CACHE,
            notional_usd DOUBLE,
            exchange_timestamp TIMESTAMP_NS,
            receipt_timestamp TIMESTAMP_NS
        ) TIMESTAMP(timestamp) PARTITION BY {partition} TTL {RETENTION} WAL
    """
    result = execute_sql(host, http_port, ddl)
    if not (result and "error" not in result):
        print(f"    ⚠️  {table}: {'no response' if result is None else result.get('error', result)}")
    wait_applied(host, http_port, table)
    rows = (
        _rows(host, http_port, f"SELECT \"column\", type, upsertKey FROM table_columns('{table}')")
        or []
    )
    for column, typ in missing_columns((r[0] for r in rows), TRADES_EXTRA_COLUMNS):
        sql = f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {typ}"
        r = execute_sql(host, http_port, sql)
        if not (r and r.get("ddl") == "OK"):
            print(f"    ⚠️  {sql}: {r}")
    ts = next((r for r in rows if r[0] == "timestamp"), None)
    if ts and ts[1] != "TIMESTAMP_NS":
        print(
            f"    ⚠️  WARNING: {table}.timestamp has type {ts[1]}, expected TIMESTAMP_NS (drop and recreate)"
        )
    ensure_ttl(host, http_port, f"ALTER TABLE {table} SET TTL {RETENTION}")
    if not rows or dedup_differs([(r[0], r[2]) for r in rows], TRADES_DEDUP_KEYS):
        sql = f"ALTER TABLE {table} DEDUP ENABLE UPSERT KEYS({', '.join(TRADES_DEDUP_KEYS)})"
        r = execute_sql(host, http_port, sql)
        print(
            f"    {'✅ DEDUP UPSERT KEYS set for ' + table if r and r.get('ddl') == 'OK' else '⚠️  DEDUP warning: ' + str(r)}"
        )


# trades, orderbooks and bbo: the designated `timestamp` is the shared writer's strictly
# increasing stamp (QuestDBWriter._stamp), so one sender appends in time order and a commit rarely
# needs an out-of-order merge. The cryptofeed process's receipt time is `receipt_timestamp`.
ORDERBOOKS_EXTRA_COLUMNS = (
    ("exchange_timestamp", "TIMESTAMP_NS"),
    ("receipt_timestamp", "TIMESTAMP_NS"),
)
BBO_TTL = os.environ.get("QUESTDB_BBO_TTL", "1 DAYS")


def table_ttls():
    """The TTL init gives every table and view (keys as in PARTITIONS)."""
    return {
        "trades": RETENTION,
        "orderbooks": "1 HOURS",
        "bbo": BBO_TTL,
        "perps_liquidity": RETENTION,
        "ingest_stats": "30 DAYS",
        "orderbooks_1s": RETENTION,
        "perps_liquidity_1m": RETENTION,
        "perps_trades_10s": "2 DAYS",
    }


def check_partitions():
    """ValueError when a configured TTL is not a whole number of its table's partitions (QuestDB
    would refuse the CREATE or the ALTER ... SET TTL)."""
    bad = [
        f"{t}: TTL {ttl} is not a whole number of {partition_by(t)} partitions"
        for t, ttl in table_ttls().items()
        if not ttl_fits_partition(ttl, partition_by(t))
    ]
    if bad:
        raise ValueError("; ".join(bad))


def partition_mismatches(tables_rows):
    """[(table, actual, configured)] for existing tables whose partitioning differs from
    PARTITIONS; tables_rows = (table_name, partitionBy) rows of tables()."""
    out = []
    for name, actual in tables_rows:
        if name in PARTITIONS and actual and normalize_partition_quiet(actual) != PARTITIONS[name]:
            out.append((name, actual, PARTITIONS[name]))
    return out


def normalize_partition_quiet(value):
    try:
        return normalize_partition(value)
    except ValueError:
        return value


def warn_partitions(host, http_port):
    """Partitioning is fixed at CREATE: print a warning for every existing table or view whose size
    differs from PARTITIONS (drop it, and its views, to change it). Never alters."""
    rows = _rows(host, http_port, "SELECT table_name, partitionBy FROM tables()") or []
    for name, actual, wanted in partition_mismatches(rows):
        print(
            f"    ⚠️  {name} is partitioned by {actual}, configured {wanted}: partitioning cannot "
            "be changed, drop and recreate the table (and its views) to apply it"
        )


def _bbo_ddl(table="bbo"):
    partition = partition_by("bbo")
    return f"""
        CREATE TABLE IF NOT EXISTS {table} (
            timestamp TIMESTAMP_NS,
            exchange SYMBOL CAPACITY 256 CACHE,
            symbol SYMBOL CAPACITY {SYMBOL_CAPACITY} CACHE,
            bid DOUBLE,
            bid_size DOUBLE,
            ask DOUBLE,
            ask_size DOUBLE,
            exchange_timestamp TIMESTAMP_NS,
            receipt_timestamp TIMESTAMP_NS
        ) TIMESTAMP(timestamp) PARTITION BY {partition} TTL {BBO_TTL} WAL
    """


def ensure_columns(host, http_port, table, wanted):
    """ADD COLUMN for every wanted (name, type) the table lacks; no ALTER when nothing differs.
    Returns the list of columns added."""
    wait_applied(host, http_port, table)
    rows = _rows(host, http_port, f"SELECT \"column\" FROM table_columns('{table}')") or []
    if not rows:  # unknown table or no answer: nothing to alter
        return []
    added = []
    for column, typ in missing_columns((r[0] for r in rows), wanted):
        sql = f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {typ}"
        r = execute_sql(host, http_port, sql)
        if r and r.get("ddl") == "OK":
            added.append(column)
        else:
            print(f"    ⚠️  {sql}: {r}")
    return added


def ensure_dedup(host, http_port, table, keys):
    """DEDUP UPSERT KEYS(keys) on `table`, only when its key set differs (every ALTER ends the
    push subscriptions on the table). Returns True when it altered."""
    wait_applied(host, http_port, table)
    rows = _rows(host, http_port, f"SELECT \"column\", upsertKey FROM table_columns('{table}')")
    if not rows or not dedup_differs([(r[0], r[-1]) for r in rows], keys):
        return False
    sql = f"ALTER TABLE {table} DEDUP ENABLE UPSERT KEYS({', '.join(keys)})"
    r = execute_sql(host, http_port, sql)
    ok = bool(r and r.get("ddl") == "OK")
    print(f"    {'✅ DEDUP UPSERT KEYS set for ' + table if ok else '⚠️  DEDUP warning: ' + str(r)}")
    return ok


def ensure_bbo_table(host, http_port, table="bbo"):
    """Create the 1-level top-of-book table (idempotent, never drops). `table` is a parameter so
    tests can use a throwaway test_* table."""
    result = execute_sql(host, http_port, _bbo_ddl(table))
    if not (result and "error" not in result):
        print(f"    ⚠️  {table}: {'no response' if result is None else result.get('error', result)}")
    if table == "bbo":
        ensure_ttl(host, http_port, f"ALTER TABLE bbo SET TTL {BBO_TTL}")
    ensure_dedup(host, http_port, table, BOOKS_DEDUP_KEYS)


def init_perps_liquidity(host, http_port):
    """Create the liquidity table and the views the perps dashboard reads (idempotent)."""
    print("\n  Creating perps liquidity table and views")
    steps = (
        ("perps_liquidity", PERPS_LIQUIDITY_DDL),
        (f"TTL perps_liquidity ({RETENTION})", PERPS_LIQUIDITY_TTL_SQL),
        ("perps_liquidity_1m view", PERPS_LIQUIDITY_1M_DDL),
        (f"TTL perps_liquidity_1m ({RETENTION})", PERPS_LIQUIDITY_1M_TTL_SQL),
        ("perps_trades_10s view", PERPS_TRADES_10S_DDL),
        ("TTL perps_trades_10s (2 DAYS)", PERPS_TRADES_10S_TTL_SQL),
    )
    for label, sql in steps:
        if label == "perps_trades_10s view":
            execute_sql(host, http_port, sql)
            result = ensure_period_refresh(host, http_port, "perps_trades_10s")
        elif (
            sql.upper().startswith(("ALTER TABLE", "ALTER MATERIALIZED VIEW"))
            and " SET TTL " in sql
        ):
            result = ensure_ttl(host, http_port, sql)
        else:
            result = execute_sql(host, http_port, sql)
        if result and (result.get("ddl") == "OK" or result.get("dataset") is not None):
            print(f"    ✅ {label}")
        else:
            error = "no response" if result is None else result.get("error", result)
            print(f"    ⚠️  {label}: {error}")
    ensure_columns(host, http_port, "perps_liquidity", LIQUIDITY_EXTRA_COLUMNS)
    ensure_dedup(host, http_port, "perps_liquidity", BOOKS_DEDUP_KEYS)


# ---------------------------------------------------------------------------------------------
# Scale-out ingest (src/ingest): ingest health, symbol capacity (spot top of book goes to bbo)
# ---------------------------------------------------------------------------------------------

# SYMBOL columns holding instrument names: a capacity below the number of distinct values makes
# QuestDB fall back to slower lookups. Default 16384; raise for very large universes.
SYMBOL_CAPACITY = int(os.environ.get("QUESTDB_SYMBOL_CAPACITY", "16384"))


# one row per worker and channel every ~10 s (src/ingest/stats.py)
INGEST_STATS_SQL = f"""
    CREATE TABLE IF NOT EXISTS ingest_stats (
        timestamp TIMESTAMP,
        worker SYMBOL CAPACITY 1024 CACHE,
        channel SYMBOL CAPACITY 16 CACHE,
        venues VARCHAR,
        symbols INT,
        msgs LONG,
        rows LONG,
        skipped LONG,
        msgs_per_s DOUBLE,
        rows_per_s DOUBLE,
        delay_p50_ms DOUBLE,
        delay_p99_ms DOUBLE,
        loop_lag_p99_ms DOUBLE,
        loop_lag_max_ms DOUBLE,
        rejections LONG,
        rss_mb DOUBLE,
        discarded LONG,
        resent LONG
    ) TIMESTAMP(timestamp) PARTITION BY {partition_by("ingest_stats")} TTL 30 DAYS WAL
"""

# the newest stats row per worker and channel: the ingest dashboard's main table
INGEST_HEALTH_VIEW_SQL = """
    CREATE VIEW IF NOT EXISTS ingest_health AS (
        SELECT * FROM ingest_stats LATEST ON timestamp PARTITION BY worker, channel
    )
"""


def _raise_symbol_capacity(host, http_port, table, column="symbol"):
    """ALTER ... SYMBOL CAPACITY on tables created with a small one (applied asynchronously)."""
    res = execute_sql(
        host,
        http_port,
        f"SELECT symbolCapacity FROM table_columns('{table}') WHERE \"column\" = '{column}'",
    )
    rows = (res or {}).get("dataset") or []
    if rows and rows[0][0] is not None and rows[0][0] < SYMBOL_CAPACITY:
        sql = f"ALTER TABLE {table} ALTER COLUMN {column} SYMBOL CAPACITY {SYMBOL_CAPACITY}"
        r = execute_sql(host, http_port, sql)
        ok = r and r.get("ddl") == "OK"
        print(
            f"    {'✅' if ok else '⚠️ '} {table}.{column} symbol capacity {rows[0][0]} -> {SYMBOL_CAPACITY}{'' if ok else f': {r}'}"
        )


def init_scale_tables(host, http_port):
    """ingest_stats (+ ingest_health), symbol capacity of trades/orderbooks/bbo."""
    print("  Creating table: ingest_stats, view ingest_health")
    for name, sql in (
        ("ingest_stats", INGEST_STATS_SQL),
        ("ingest_health", INGEST_HEALTH_VIEW_SQL),
    ):
        result = execute_sql(host, http_port, sql)
        if result and result.get("ddl") == "OK":
            print(f"    ✅ {name}")
        else:
            print(f"    ⚠️  {name}: {result}")
    # discarded: rows a producer discarded because the shared shared writer was down too long
    # resent: frames a producer sent again after a lost shared-writer connection (possible
    # duplicates in orderbooks / bbo)
    ensure_columns(host, http_port, "ingest_stats", (("discarded", "LONG"), ("resent", "LONG")))
    for table in ("trades", "orderbooks", "bbo"):
        _raise_symbol_capacity(host, http_port, table)
    refresh_invalid_views(host, http_port)


def refresh_invalid_views(host, http_port):
    """A materialized view goes 'invalid' after e.g. TRUNCATE of its base table and then stops
    refreshing; rebuild such views from their base tables."""
    res = execute_sql(
        host,
        http_port,
        "SELECT view_name, invalidation_reason FROM materialized_views() "
        "WHERE view_status = 'invalid'",
    )
    for name, reason in (res or {}).get("dataset") or []:
        r = execute_sql(host, http_port, f"REFRESH MATERIALIZED VIEW {name} FULL")
        ok = r and r.get("ddl") == "OK"
        print(
            f"    {'✅' if ok else '⚠️ '} refreshed invalid view {name} ({reason}){'' if ok else f': {r}'}"
        )


def execute_sql(host, port, sql):
    """Execute SQL via QuestDB HTTP REST API (QUESTDB_TOKEN: bearer token in multi-tenant mode)"""
    return rest_sql(f"http://{host}:{port}/exec", sql, os.environ.get("QUESTDB_TOKEN") or None)


def init_tables(host="localhost", http_port=9000, wait_for_db=True, max_retries=30):
    """
    Initialize QuestDB tables with proper schema, TTL settings, and materialized views

    Args:
        host: QuestDB hostname (default: 'localhost'; the command line defaults to 'questdb')
        http_port: HTTP port for REST API (default: 9000)
        wait_for_db: Wait for database to be ready (default: True)
        max_retries: Maximum connection retry attempts (default: 30)
    """
    check_partitions()  # a TTL that does not fit its partition size fails here, not mid-init

    if wait_for_db:
        print(f"Waiting for QuestDB at {host}:{http_port}...")
        # execute_sql returns None (it does not raise) while QuestDB is unreachable
        for attempt in range(max_retries):
            if execute_sql(host, http_port, "SELECT 1"):
                print("✅ QuestDB is ready!")
                break
            if attempt < max_retries - 1:
                print(f"  Attempt {attempt + 1}/{max_retries}: QuestDB not ready yet, waiting...")
                time.sleep(2)
            else:
                print(f"❌ Failed to connect to QuestDB after {max_retries} attempts")
                sys.exit(1)

    print("\n📊 Initializing QuestDB tables...")

    print("  Creating table: trades")
    ensure_trades_table(host, http_port)

    # orderbooks: bids/asks as DOUBLE[][]; receipt_timestamp is added by ensure_columns below
    print("  Creating table: orderbooks")
    orderbooks_sql = f"""
        CREATE TABLE IF NOT EXISTS orderbooks (
            timestamp TIMESTAMP_NS,
            exchange SYMBOL CAPACITY 256 CACHE,
            symbol SYMBOL CAPACITY 256 CACHE,
            bids DOUBLE[][],  -- 2D array: [[prices...], [volumes...]]
            asks DOUBLE[][],  -- 2D array: [[prices...], [volumes...]]
            exchange_timestamp TIMESTAMP_NS
        ) TIMESTAMP(timestamp) PARTITION BY {partition_by("orderbooks")} WAL
    """
    result = execute_sql(host, http_port, orderbooks_sql)
    if result and (result.get("ddl") == "OK" or result.get("dataset") is not None):
        print("    ✅ orderbooks table created successfully")
    elif (
        result
        and "error" in result
        and "TABLE" in result["error"]
        and "exists" in result["error"].lower()
    ):
        print("    ✅ orderbooks table already exists")
    else:
        print(
            f"    ⚠️  Warning: {'Unknown error' if result is None else result.get('error', 'Unknown error')}"
        )

    # Verify orderbooks table has correct timestamp type
    print("    Verifying orderbooks table schema...")
    verify_sql = "SHOW COLUMNS FROM orderbooks"
    result = execute_sql(host, http_port, verify_sql)
    if result and "dataset" in result:
        timestamp_col = next((col for col in result["dataset"] if col[0] == "timestamp"), None)
        if timestamp_col:
            actual_type = timestamp_col[1]
            if actual_type == "TIMESTAMP_NS":
                print(
                    f"    ✅ orderbooks.timestamp has correct type: {actual_type} (nanosecond precision)"
                )
            else:
                print(
                    f"    ⚠️  WARNING: orderbooks.timestamp has type {actual_type}, expected TIMESTAMP_NS"
                )
                print("       This may cause precision issues. Consider dropping and recreating.")

    # Apply TTL to orderbooks (1 hour retention); only when it differs (see ensure_ttl)
    print("    Configuring TTL: orderbooks (1 HOURS)")
    ensure_ttl(host, http_port, "ALTER TABLE orderbooks SET TTL 1 HOURS")
    ensure_columns(host, http_port, "orderbooks", ORDERBOOKS_EXTRA_COLUMNS)
    ensure_dedup(host, http_port, "orderbooks", BOOKS_DEDUP_KEYS)

    print("  Creating table: bbo")
    ensure_bbo_table(host, http_port)

    # Create materialized view with IF NOT EXISTS
    print("  Creating materialized view: orderbooks_1s")
    mv_sql = f"""
        CREATE MATERIALIZED VIEW IF NOT EXISTS orderbooks_1s AS (
        SELECT
            timestamp,
            exchange,
            symbol,
            last(bids) AS bids,
            last(asks) AS asks
        FROM orderbooks
        SAMPLE BY 1s
        ) PARTITION BY {partition_by("orderbooks_1s")} TTL {RETENTION}
    """
    result = execute_sql(host, http_port, mv_sql)
    if result and result.get("ddl") == "OK":
        print("    ✅ Materialized view created successfully")
    elif (
        result
        and "error" in result
        and "VIEW" in result["error"]
        and "exists" in result["error"].lower()
    ):
        print("    ✅ Materialized view already exists")
    elif result and "error" in result:
        print(f"    ❌ Error creating view: {result['error']}")
    else:
        print("    ✅ Materialized view created")

    ensure_ttl(host, http_port, f"ALTER MATERIALIZED VIEW orderbooks_1s SET TTL {RETENTION}")
    ensure_period_refresh(host, http_port, "orderbooks_1s")
    drop_retired_views(host, http_port)

    # Verify schemas
    print("\n  Verifying table schemas...")

    # Verify trades table schema
    result = execute_sql(host, http_port, "SELECT \"column\", type FROM table_columns('trades')")
    if result and result.get("dataset"):
        print("    ✅ trades table schema verified")
        print(f"      Columns: {[col[0] for col in result['dataset']]}")

    # Verify orderbooks table schema
    result = execute_sql(
        host, http_port, "SELECT \"column\", type FROM table_columns('orderbooks')"
    )
    if result and result.get("dataset"):
        print("    ✅ orderbooks table schema verified")
        array_columns = [col[0] for col in result["dataset"] if "[]" in col[1]]
        if array_columns:
            print(f"      Array columns: {array_columns}")

    # Verify materialized view
    mv_check_sql = "SELECT view_name FROM materialized_views() WHERE view_name = 'orderbooks_1s'"
    result = execute_sql(host, http_port, mv_check_sql)
    if result and "dataset" in result and result["dataset"]:
        print("    ✅ materialized view orderbooks_1s verified")

    init_perps_liquidity(host, http_port)
    init_scale_tables(host, http_port)
    warn_partitions(host, http_port)

    print("\n✅ QuestDB initialization complete!\n")

    # Print configuration summary
    print("📋 Table Configuration Summary:")
    print(f"  {'Table':<25} {'Type':<25} {'Partition':<10} {'TTL':<15}")
    print(f"  {'-' * 25} {'-' * 25} {'-' * 10} {'-' * 15}")
    ttls = table_ttls()
    for name, kind in (
        ("trades", "DEDUP on trade_id"),
        ("orderbooks", "DOUBLE[][] Arrays"),
        ("orderbooks_1s", "Materialized View"),
        ("bbo", "top of book (spot + perps)"),
        ("ingest_stats", "worker health"),
    ):
        print(f"  {name:<25} {kind:<25} {partition_by(name):<10} {ttls[name]:<15}")
    print()
    print("📊 Ready for crypto data ingestion!")
    print("   - trades: individual trade events (DEDUP on timestamp, exchange, symbol, trade_id)")
    print("   - orderbooks: DOUBLE[][] bid/ask levels, stamped by the shared writer (DEDUP)")
    print("   - orderbooks_1s: 1-second sampled orderbook snapshots")
    print()


if __name__ == "__main__":
    host = sys.argv[1] if len(sys.argv) > 1 else "questdb"

    init_tables(host=host, wait_for_db=True)
