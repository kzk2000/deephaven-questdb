"""
Integration tests for SQL query execution via REST API
"""

import sys
import time
from pathlib import Path

import pytest

from ..conftest import TEST_HOST, TEST_PORT

# Add src directory to path
src_path = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(src_path))


def test_execute_select_query(writer):
    """Test executing SELECT query"""
    result = writer.execute_sql("SELECT count() FROM trades")

    assert result is not None
    assert "dataset" in result
    assert isinstance(result["dataset"], list)


def test_execute_show_tables_query(writer):
    """Test executing SHOW TABLES query"""
    result = writer.execute_sql("SHOW TABLES")

    assert result is not None
    assert "dataset" in result

    # Find our tables
    tables = [row[0] for row in result["dataset"]]
    assert "trades" in tables
    assert "orderbooks" in tables


def test_query_with_filter(writer):
    """Test query with WHERE clause"""
    result = writer.execute_sql("SELECT count() FROM trades WHERE symbol = 'BTC-USD'")

    assert result is not None
    assert "dataset" in result


def test_query_with_limit(writer):
    """Test query with LIMIT"""
    result = writer.execute_sql("SELECT * FROM trades ORDER BY timestamp DESC LIMIT 5")

    assert result is not None
    assert "dataset" in result
    assert len(result["dataset"]) <= 5


def test_query_with_aggregation(writer):
    """Test query with aggregation function"""
    result = writer.execute_sql("SELECT symbol, count() as trade_count FROM trades GROUP BY symbol")

    assert result is not None
    assert "dataset" in result


def test_init_script_is_idempotent_and_leaves_contract_columns(writer):
    """Start-up runs init on every container start; it must be safe to run again.

    Runs against the throwaway test table only: an ALTER on a live table ends every push
    subscription on it."""
    import init_questdb_tables as init

    table = writer.trades_table

    def applied():
        """Wait until the WAL has applied every ALTER: table_columns shows the applied state,
        so reading it earlier makes init see a stale schema and (rightly) ALTER again."""
        for _ in range(100):
            row = writer.execute_sql(
                f"SELECT writerTxn, sequencerTxn FROM wal_tables() WHERE name = '{table}'"
            )["dataset"]
            if row and row[0][0] == row[0][1]:
                return
            time.sleep(0.1)

    for _ in range(2):
        init.ensure_trades_table(TEST_HOST, TEST_PORT, table=table)
        applied()
    columns = {
        row[0]: row[1]
        for row in writer.execute_sql(f"SELECT \"column\", type FROM table_columns('{table}')")[
            "dataset"
        ]
    }
    for name, _ in init.TRADES_EXTRA_COLUMNS:
        assert name in columns, f"{table}.{name} missing"
    assert columns["contract_size"] == "DOUBLE"
    assert columns["contract_type"] == "SYMBOL"
    ttl = writer.execute_sql(f"SELECT ttlValue, ttlUnit FROM tables() WHERE table_name = '{table}'")
    assert ttl["dataset"] == [[3, "DAY"]]  # the 3-day retention of trades
    # a second run must not touch an up-to-date table (an ALTER would add a sequencer txn)
    version = lambda: writer.execute_sql(  # noqa: E731
        f"SELECT sequencerTxn FROM wal_tables() WHERE name = '{table}'"
    )["dataset"][0][0]
    applied()
    before = version()
    init.ensure_trades_table(TEST_HOST, TEST_PORT, table=table)
    applied()
    assert version() == before


def test_materialized_view_ttl_is_set_once(writer):
    """`ALTER MATERIALIZED VIEW ... SET TTL` (used for orderbooks_1s and perps_liquidity_1m) works and is
    not repeated when the view already has that TTL. Throwaway table and view only."""
    import init_questdb_tables as init

    table = writer.trades_table
    view = f"{table}_mv"
    init.ensure_trades_table(TEST_HOST, TEST_PORT, table=table)
    try:
        r = writer.execute_sql(
            f"CREATE MATERIALIZED VIEW IF NOT EXISTS {view} AS "
            f"(SELECT timestamp, exchange, last(price) AS p FROM {table} SAMPLE BY 1m) PARTITION BY HOUR"
        )
        assert r and "error" not in r, r
        sql = f"ALTER MATERIALIZED VIEW {view} SET TTL 3 DAYS"
        assert init.ensure_ttl(TEST_HOST, TEST_PORT, sql).get("unchanged") is not True
        for _ in range(100):  # tables() shows the applied state
            row = writer.execute_sql(
                f"SELECT ttlValue, ttlUnit FROM tables() WHERE table_name = '{view}'"
            )["dataset"]
            if row == [[3, "DAY"]]:
                break
            time.sleep(0.1)
        assert row == [[3, "DAY"]]
        assert init.ensure_ttl(TEST_HOST, TEST_PORT, sql).get("unchanged") is True
    finally:
        writer.execute_sql(f"DROP MATERIALIZED VIEW IF EXISTS {view}")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
