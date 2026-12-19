"""
Unit tests for the QuestDB table initialization constants. No server needed.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import init_questdb_tables as init  # noqa: E402


def test_trades_dedup_keys_include_the_designated_timestamp_and_trade_id():
    # QuestDB requires the designated timestamp among the keys; trade_id keeps distinct trades
    # that share a timestamp from being merged
    assert init.TRADES_DEDUP_KEYS[0] == "timestamp"
    assert "trade_id" in init.TRADES_DEDUP_KEYS
    assert {"exchange", "symbol"} <= set(init.TRADES_DEDUP_KEYS)


def test_dedup_sql_is_built_from_the_keys():
    assert init.TRADES_DEDUP_SQL == (
        "ALTER TABLE trades DEDUP ENABLE UPSERT KEYS(timestamp, exchange, symbol, trade_id)"
    )


def test_trades_has_contract_and_notional_columns():
    names = [name for name, _ in init.TRADES_EXTRA_COLUMNS]
    assert names == [
        "size_native",
        "size_unit",
        "contract_size",
        "contract_type",
        "notional_usd",
        "exchange_timestamp",
        "receipt_timestamp",
    ]


def test_script_still_exposes_its_entry_points():
    # guards against an edit that drops a helper the constants-only tests would never touch
    assert callable(init.execute_sql)
    assert callable(init.init_tables)


def test_liquidity_table_has_every_metric_column():
    import liquidity

    ddl = init.PERPS_LIQUIDITY_DDL
    assert "PARTITION BY HOUR" in ddl and "perps_liquidity" in ddl
    for column in liquidity.LIQUIDITY_DOUBLE_COLUMNS + liquidity.LIQUIDITY_LONG_COLUMNS:
        assert f"{column} " in ddl, column
    # the headline buckets and slippage sizes the dashboard reads
    for column in ("bid_usd_1bp", "ask_usd_100bp", "buy_slip_bps_1m", "sell_slip_bps_10k"):
        assert column in ddl


def test_liquidity_view_exists():
    # every table and view is hourly: smaller partitions bound the rewrite of each commit
    for ddl in (
        init.PERPS_LIQUIDITY_1M_DDL,
        init.PERPS_TRADES_10S_DDL,
    ):
        assert ") PARTITION BY HOUR" in ddl

    assert "perps_liquidity_1m" in init.PERPS_LIQUIDITY_1M_DDL
    assert "SAMPLE BY 1m" in init.PERPS_LIQUIDITY_1M_DDL
    assert "avg(bid_usd_100bp)" in init.PERPS_LIQUIDITY_1M_DDL
    assert "min(bid_reach_bps)" in init.PERPS_LIQUIDITY_1M_DDL  # worst coverage, not an average


def test_ten_second_views_back_the_dashboard_windows():
    assert "perps_trades_10s" in init.PERPS_TRADES_10S_DDL
    assert "SAMPLE BY 10s" in init.PERPS_TRADES_10S_DDL
    assert "contract_type <> 'spot'" in init.PERPS_TRADES_10S_DDL
    for column in (
        "open",
        "high",
        "low",
        "close",
        "volume_base",
        "notional_usd",
        "buy_notional_usd",
        "trades",
    ):
        assert f"AS {column}" in init.PERPS_TRADES_10S_DDL
    assert not hasattr(init, "PERPS_TRADES_1M_DDL")  # dropped: nothing read it
    assert not hasattr(init, "SPOT_TRADES_10S_DDL")  # dropped: the dashboard reads raw trades
    assert init.PERPS_TRADES_10S_TTL_SQL.startswith("ALTER MATERIALIZED VIEW perps_trades_10s")


def test_parse_ttl_sql():
    assert init.parse_ttl_sql("ALTER TABLE perps_liquidity SET TTL 3 DAYS") == (
        "perps_liquidity",
        3,
        "DAY",
    )
    assert init.parse_ttl_sql("ALTER MATERIALIZED VIEW perps_trades_10s SET TTL 2 DAYS")[2] == "DAY"
    assert init.parse_ttl_sql("ALTER TABLE orderbooks SET TTL 1 HOURS") == ("orderbooks", 1, "HOUR")
    assert init.parse_ttl_sql("ALTER TABLE t DEDUP ENABLE UPSERT KEYS(a)") is None


def _fake_server(monkeypatch, state):
    """execute_sql stand-in: answers the state queries, records every statement that changes."""
    changes = []

    def fake(host, port, sql):
        up = sql.upper()
        if "FROM TABLES()" in up:
            return {"dataset": [list(state["ttl"])]}
        if "FROM TABLE_COLUMNS" in up:
            return {"dataset": state["columns"]}
        if up.startswith(("ALTER", "CREATE")):
            changes.append(sql)
        return {"ddl": "OK"}

    monkeypatch.setattr(init, "execute_sql", fake)
    return changes


def _trades_columns(keys=init.TRADES_DEDUP_KEYS):
    names = ["timestamp", "exchange", "symbol", "price", "size", "side", "trade_id"]
    names += [n for n, _ in init.TRADES_EXTRA_COLUMNS]
    return [[n, "TIMESTAMP_NS" if n == "timestamp" else "X", n in keys] for n in names]


def test_ttl_is_only_altered_when_it_differs(monkeypatch):
    state = {"ttl": (1, "HOUR"), "columns": []}
    changes = _fake_server(monkeypatch, state)
    init.ensure_ttl("h", 1, "ALTER TABLE orderbooks SET TTL 1 HOURS")
    assert changes == []  # same TTL: no ALTER, no metadata bump
    init.ensure_ttl("h", 1, "ALTER TABLE orderbooks SET TTL 2 HOURS")
    assert changes == ["ALTER TABLE orderbooks SET TTL 2 HOURS"]


def test_up_to_date_trades_table_issues_no_alter(monkeypatch):
    changes = _fake_server(monkeypatch, {"ttl": (3, "DAY"), "columns": _trades_columns()})
    init.ensure_trades_table("h", 1, table="test_trades")
    assert [c for c in changes if c.upper().startswith("ALTER")] == []


def test_missing_column_and_dedup_are_the_only_alters(monkeypatch):
    cols = [c for c in _trades_columns(keys=()) if c[0] != "notional_usd"]
    changes = _fake_server(monkeypatch, {"ttl": (3, "DAY"), "columns": cols})
    init.ensure_trades_table("h", 1, table="test_trades")
    alters = [c for c in changes if c.upper().startswith("ALTER")]
    assert len(alters) == 2
    assert "ADD COLUMN IF NOT EXISTS notional_usd" in alters[0]
    assert alters[1].startswith("ALTER TABLE test_trades DEDUP ENABLE UPSERT KEYS(timestamp")


def test_trades_without_ttl_gets_the_retention_once(monkeypatch):
    state = {"ttl": (0, "HOUR"), "columns": _trades_columns()}  # how the live table started
    changes = _fake_server(monkeypatch, state)
    init.ensure_trades_table("h", 1, table="test_trades")
    assert [c for c in changes if c.upper().startswith("ALTER")] == [
        "ALTER TABLE test_trades SET TTL 3 DAYS"
    ]
    state["ttl"] = (3, "DAY")  # applied: the next start alters nothing
    changes.clear()
    init.ensure_trades_table("h", 1, table="test_trades")
    assert [c for c in changes if c.upper().startswith("ALTER")] == []


def test_retention_is_three_days_for_everything_without_a_policy():
    assert init.RETENTION == "3 DAYS"
    assert "TTL 3 DAYS" in init.PERPS_LIQUIDITY_1M_DDL
    assert init.PERPS_LIQUIDITY_1M_TTL_SQL == (
        "ALTER MATERIALIZED VIEW perps_liquidity_1m SET TTL 3 DAYS"
    )
    assert init.parse_ttl_sql(init.PERPS_LIQUIDITY_1M_TTL_SQL) == ("perps_liquidity_1m", 3, "DAY")


def test_orderbooks_1s_gets_the_retention_and_shorter_ttls_are_left_alone(monkeypatch):
    """init_tables as a whole: only trades, orderbooks_1s and perps_liquidity_1m lose their 'no TTL'."""
    ttls = {
        "trades": (0, "HOUR"),
        "orderbooks_1s": (0, "HOUR"),
        "perps_liquidity_1m": (0, "HOUR"),
        "orderbooks": (1, "HOUR"),
        "bbo": (1, "DAY"),
        "perps_liquidity": (3, "DAY"),
        "perps_trades_10s": (2, "DAY"),
    }
    changes = []

    def fake(host, port, sql):
        up = sql.upper()
        if "FROM TABLES()" in up:
            name = sql.split("table_name = '")[1].split("'")[0]
            return {"dataset": [list(ttls[name])]} if name in ttls else {"dataset": []}
        if "FROM TABLE_COLUMNS" in up:
            return {"dataset": _trades_columns()}
        if "FROM WAL_TABLES" in up:
            return {"dataset": [[1, 1]]}
        if up.startswith("ALTER") and "SET TTL" in up:
            changes.append(sql)
        return {"ddl": "OK", "dataset": []}

    monkeypatch.setattr(init, "execute_sql", fake)
    monkeypatch.setattr(init.time, "sleep", lambda s: None)
    init.ensure_trades_table("h", 1)
    init.ensure_bbo_table("h", 1)
    init.ensure_ttl("h", 1, "ALTER TABLE orderbooks SET TTL 1 HOURS")
    init.ensure_ttl("h", 1, "ALTER MATERIALIZED VIEW orderbooks_1s SET TTL 3 DAYS")
    init.init_perps_liquidity("h", 1)
    # orderbooks (1 HOUR), bbo (1 DAY), the 2-day and 3-day policies: untouched
    assert sorted(changes) == [
        "ALTER MATERIALIZED VIEW orderbooks_1s SET TTL 3 DAYS",
        "ALTER MATERIALIZED VIEW perps_liquidity_1m SET TTL 3 DAYS",
        "ALTER TABLE trades SET TTL 3 DAYS",
    ]


def test_orderbooks_gets_receipt_timestamp_once(monkeypatch):
    old = [
        [n, "X"] for n in ("timestamp", "exchange", "symbol", "bids", "asks", "exchange_timestamp")
    ]
    state = {"ttl": (1, "HOUR"), "columns": old}
    changes = _fake_server(monkeypatch, state)
    added = init.ensure_columns("h", 1, "orderbooks", init.ORDERBOOKS_EXTRA_COLUMNS)
    assert added == ["receipt_timestamp"]
    assert changes == [
        "ALTER TABLE orderbooks ADD COLUMN IF NOT EXISTS receipt_timestamp TIMESTAMP_NS"
    ]
    # up to date: no ALTER at all
    state["columns"] = old + [["receipt_timestamp", "TIMESTAMP_NS"]]
    changes.clear()
    assert init.ensure_columns("h", 1, "orderbooks", init.ORDERBOOKS_EXTRA_COLUMNS) == []
    assert changes == []


def test_bbo_table_is_created_idempotently_and_never_dropped(monkeypatch):
    changes = _fake_server(monkeypatch, {"ttl": (1, "DAY"), "columns": []})
    init.ensure_bbo_table("h", 1)
    init.ensure_bbo_table("h", 1)
    assert all(c.strip().upper().startswith("CREATE TABLE IF NOT EXISTS BBO") for c in changes)
    ddl = init._bbo_ddl().upper()
    assert "PARTITION BY HOUR" in ddl and "TTL 1 DAYS" in ddl and "WAL" in ddl
    for col in ("BID_SIZE", "ASK_SIZE", "EXCHANGE_TIMESTAMP", "RECEIPT_TIMESTAMP"):
        assert col in ddl
    assert not any("DROP" in c.upper() for c in changes)


def test_init_waits_for_the_wal_before_deciding_to_alter(monkeypatch):
    """table_columns shows applied state: while a DEDUP ALTER is still pending, re-reading it
    must wait instead of issuing the ALTER again."""
    seen = {"polls": 0}
    changes = []

    def fake(host, port, sql):
        up = sql.upper()
        if "FROM WAL_TABLES" in up:
            seen["polls"] += 1
            return {"dataset": [[5, 5] if seen["polls"] > 2 else [4, 5]]}  # applied on 3rd poll
        if "FROM TABLES()" in up:
            return {"dataset": [[3, "DAY"]]}
        if "FROM TABLE_COLUMNS" in up:
            return {"dataset": _trades_columns()}  # up to date once the WAL caught up
        if up.startswith(("ALTER", "CREATE")):
            changes.append(sql)
        return {"ddl": "OK"}

    monkeypatch.setattr(init, "execute_sql", fake)
    monkeypatch.setattr(init.time, "sleep", lambda s: None)
    init.ensure_trades_table("h", 1, table="test_trades")
    assert seen["polls"] >= 3
    assert [c for c in changes if c.upper().startswith("ALTER")] == []


def test_scale_tables_no_longer_create_quotes_and_never_drop(monkeypatch):
    """Spot top of book lives in bbo: init creates neither quotes nor quotes_1s, drops nothing."""
    seen = []

    def fake(host, port, sql):
        seen.append(sql)
        return {"ddl": "OK", "dataset": []}

    monkeypatch.setattr(init, "execute_sql", fake)
    init.init_scale_tables("h", 1)
    text = " ".join(seen).lower()
    assert "ingest_stats" in text and "ingest_health" in text
    assert "quotes" not in text
    assert not any("DROP" in c.upper() for c in seen)


def test_period_refresh_only_alters_when_it_differs(monkeypatch):
    assert init.period_differs([["manual", 0, 0]], 5, 1)
    assert init.period_differs([["manual", None, None]], 5, 1)
    assert init.period_differs([["timer", 5, 1]], 5, 1)
    assert init.period_differs([["immediate", 5, 1]], 5, 1)  # refreshed on every base commit
    assert not init.period_differs([["manual", 5, 1]], 5, 1)
    assert not init.period_differs([["manual", 0, 0]], 0, 0)
    assert not init.period_differs([], 5, 1)  # unknown view: nothing to alter

    sent = []

    def fake(host, port, sql):
        sent.append(sql)
        if "FROM materialized_views()" in sql:
            return {"dataset": [state]}
        return {"ddl": "OK"}

    monkeypatch.setattr(init, "execute_sql", fake)
    state = ["immediate", 0, 0]
    init.ensure_period_refresh("h", 1, "orderbooks_1s")
    assert sent[-1] == (
        "ALTER MATERIALIZED VIEW orderbooks_1s SET REFRESH MANUAL PERIOD (LENGTH 5s DELAY 1s)"
    )
    init.ensure_period_refresh("h", 1, "perps_liquidity_1m")
    assert sent[-1] == "ALTER MATERIALIZED VIEW perps_liquidity_1m SET REFRESH MANUAL"
    sent.clear()
    state = ["manual", 10, 2]
    assert init.ensure_period_refresh("h", 1, "perps_trades_10s").get("unchanged")
    assert not any(q.startswith("ALTER") for q in sent)


def test_retired_views_are_dropped_idempotently(monkeypatch):
    sent = []
    monkeypatch.setattr(init, "execute_sql", lambda h, p, sql: sent.append(sql) or {"ddl": "OK"})
    init.drop_retired_views("h", 1)
    assert sent == ["DROP MATERIALIZED VIEW IF EXISTS spot_trades_10s"]


def test_partition_sizes_default_to_today_and_normalize():
    assert init.DEFAULT_PARTITIONS["trades"] == "HOUR"
    assert init.DEFAULT_PARTITIONS["orderbooks"] == "5 MINUTES"
    assert init.DEFAULT_PARTITIONS["ingest_stats"] == "DAY"
    assert init.normalize_partition("hour") == "HOUR"
    assert init.normalize_partition("5 minute") == "5 MINUTES"
    assert init.normalize_partition(" 15MINUTES ") == "15 MINUTES"
    for bad in ("7 MINUTES", "60 MINUTES", "NONE", "SECOND", ""):
        with pytest.raises(ValueError):
            init.normalize_partition(bad)


def test_partitions_env_spec_is_parsed_and_checked():
    assert init.parse_partitions("orderbooks=5 MINUTES, bbo = 15 minutes") == {
        "orderbooks": "5 MINUTES",
        "bbo": "15 MINUTES",
    }
    assert init.parse_partitions("") == {} and init.parse_partitions(None) == {}
    for bad in ("nosuchtable=HOUR", "orderbooks", "orderbooks=7 MINUTES"):
        with pytest.raises(ValueError):
            init.parse_partitions(bad)


def test_ddl_uses_the_configured_partition(monkeypatch):
    monkeypatch.setitem(init.PARTITIONS, "bbo", "5 MINUTES")
    monkeypatch.setitem(init.PARTITIONS, "perps_trades_10s", "10 MINUTES")
    assert "PARTITION BY 5 MINUTES TTL 1 DAYS WAL" in " ".join(init._bbo_ddl().split())
    assert ") PARTITION BY 10 MINUTES" in init._perps_trades_view_ddl("perps_trades_10s", "10s")
    sent = []
    monkeypatch.setattr(init, "execute_sql", lambda h, p, sql: sent.append(sql) or {"ddl": "OK"})
    monkeypatch.setattr(init, "wait_applied", lambda *a, **k: None)
    monkeypatch.setattr(init, "ensure_ttl", lambda *a, **k: {"unchanged": True})
    init.ensure_trades_table("h", 1, table="test_trades_part", partition="30 minutes")
    assert "PARTITION BY 30 MINUTES TTL" in sent[0]


def test_ttl_must_be_a_whole_number_of_partitions(monkeypatch):
    assert init.ttl_fits_partition("1 HOURS", "5 MINUTES")
    assert init.ttl_fits_partition("3 DAYS", "HOUR")
    assert init.ttl_fits_partition("30 DAYS", "DAY")
    assert not init.ttl_fits_partition("1 HOURS", "DAY")
    assert not init.ttl_fits_partition("3 DAYS", "WEEK")
    assert init.ttl_fits_partition("2 WEEKS", "WEEK")
    assert init.ttl_fits_partition("1 MONTHS", "DAY")
    assert not init.ttl_fits_partition("3 DAYS", "MONTH")
    init.check_partitions()  # the shipped configuration
    monkeypatch.setitem(init.PARTITIONS, "orderbooks", "DAY")  # TTL 1 HOURS
    with pytest.raises(ValueError, match="orderbooks"):
        init.check_partitions()


def test_partition_mismatch_only_warns_for_known_tables(monkeypatch):
    monkeypatch.setitem(init.PARTITIONS, "orderbooks", "5 MINUTES")
    rows = [["orderbooks", "HOUR"], ["trades", "HOUR"], ["other", "DAY"], ["bbo", None]]
    assert init.partition_mismatches(rows) == [("orderbooks", "HOUR", "5 MINUTES")]
    assert init.partition_mismatches([["orderbooks", "5 MINUTES"]]) == []
