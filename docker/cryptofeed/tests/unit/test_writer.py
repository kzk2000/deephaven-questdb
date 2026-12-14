"""
Unit tests for QuestDB writer basic functionality
"""

import sys
import time
from pathlib import Path

# Add src directory to path
src_path = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(src_path))

from questdb_writer import QuestDBWriter


def test_writer_verbose_mode():
    """Test verbose mode can be disabled"""
    # This should not print anything
    writer = QuestDBWriter(host="localhost", verbose=False)
    assert writer.verbose is False
    writer.close()


def test_writer_connection_attributes():
    """Test writer has correct connection attributes"""
    writer = QuestDBWriter(
        host="testhost", ilp_port=9999, http_port=8888, protocol="http", verbose=False
    )

    assert writer.host == "testhost"
    assert writer.ilp_port == 9999
    assert writer.http_port == 8888
    assert writer.base_url == "http://testhost:8888/exec"
    assert writer.conf == "http::addr=testhost:9999;"

    writer.close()


def test_writer_default_tables():
    """Test default destination tables and that they are configurable"""
    writer = QuestDBWriter(host="localhost", verbose=False)
    assert writer.trades_table == "trades"
    assert writer.orderbooks_table == "orderbooks"
    writer.close()

    writer = QuestDBWriter(
        host="localhost", verbose=False, trades_table="t_x", orderbooks_table="o_x"
    )
    assert writer.trades_table == "t_x"
    assert writer.orderbooks_table == "o_x"
    writer.close()


def test_writer_has_methods():
    """Test writer instance has all required methods"""
    writer = QuestDBWriter(host="localhost", verbose=False)

    assert callable(writer.write_trade)
    assert callable(writer.write_orderbook)
    assert callable(writer.execute_sql)
    assert callable(writer.flush)
    assert callable(writer.close)

    writer.close()


def test_writer_close_is_safe():
    """Test close() can be called multiple times safely"""
    writer = QuestDBWriter(host="localhost", verbose=False)

    # Should not raise exception
    writer.close()
    writer.close()  # Second close should be safe


def test_auto_flush_interval_comes_from_the_environment(mock_connect, mock_sender, monkeypatch):
    monkeypatch.setenv("QUESTDB_AUTO_FLUSH_MS", "250")
    monkeypatch.setenv("QUESTDB_FLUSH_MODE", "interval")
    writer = QuestDBWriter(host="questdb", verbose=False)
    assert writer.conf == "ws::addr=questdb:9000;auto_flush_interval=250;"
    # an explicit argument wins over the environment
    writer = QuestDBWriter(host="questdb", verbose=False, auto_flush_interval_ms=10)
    assert writer.conf == "ws::addr=questdb:9000;auto_flush_interval=10;"


def test_default_protocol_is_qwp_with_short_auto_flush(mock_connect, mock_sender):
    writer = QuestDBWriter(host="questdb", verbose=False, flush_mode="interval")
    assert writer.protocol == "ws"
    assert writer.conf == "ws::addr=questdb:9000;auto_flush_interval=50;"
    mock_connect.assert_called_once()
    assert mock_connect.call_args.args[0] == writer.conf
    assert mock_connect.call_args.kwargs["error_handler"] is writer._error_handler
    mock_sender.from_conf.assert_not_called()
    mock_connect.return_value.sender.return_value.__enter__.assert_called_once()
    writer.close()


def test_env_var_selects_ilp_http(monkeypatch, mock_connect, mock_sender):
    monkeypatch.setenv("QUESTDB_PROTOCOL", "http")
    writer = QuestDBWriter(host="questdb", verbose=False)
    assert writer.protocol == "http"
    assert writer.conf == "http::addr=questdb:9000;"
    mock_sender.from_conf.assert_called_once_with("http::addr=questdb:9000;")
    mock_connect.assert_not_called()
    writer.close()


def test_explicit_protocol_beats_env(monkeypatch, mock_connect):
    monkeypatch.setenv("QUESTDB_PROTOCOL", "http")
    writer = QuestDBWriter(
        host="questdb",
        protocol="ws",
        auto_flush_interval_ms=10,
        verbose=False,
        flush_mode="interval",
    )
    assert writer.conf == "ws::addr=questdb:9000;auto_flush_interval=10;"
    writer.close()


def test_rows_are_appended_without_per_tick_flush(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    sender = mock_connect.return_value.sender.return_value
    writer.write_trade(
        {
            "exchange": "COINBASE",
            "symbol": "BTC-USD",
            "side": "buy",
            "price": 1.0,
            "amount": 2.0,
            "id": "7",
            "timestamp": 1_700_000_000.5,
            "receipt_timestamp": 1_700_000_000.6,
        }
    )
    sender.row.assert_called_once()
    assert sender.row.call_args.args[0] == "trades"
    sender.flush.assert_not_called()  # the background flush interval publishes it
    writer.close()


def _trade(**overrides):
    base = {
        "exchange": "KRAKEN",
        "symbol": "BTC-USD",
        "side": "sell",
        "price": 1.0,
        "amount": 2.0,
        "timestamp": 1_700_000_000.5,
        "receipt_timestamp": 1_700_000_000.6,
    }
    base.update(overrides)
    return base


def _written_trade_ids(sender):
    return [call.kwargs["columns"]["trade_id"] for call in sender.row.call_args_list]


def test_trade_id_is_passed_through_as_a_string(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_trade(_trade(id=12345))
    writer.write_trade(_trade(id="abc"))
    assert _written_trade_ids(mock_connect.return_value.sender.return_value) == ["12345", "abc"]
    writer.close()


def _last_row(mock_connect):
    return mock_connect.return_value.sender.return_value.row.call_args.kwargs


def test_spot_trades_get_identity_contract_columns(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_trade(_trade(id="1", price=82000.0, amount=0.5))
    row = _last_row(mock_connect)
    assert row["columns"]["size"] == 0.5
    assert row["columns"]["size_native"] == 0.5
    assert row["columns"]["contract_size"] == 1.0
    assert row["columns"]["notional_usd"] == 41000.0
    assert row["symbols"]["size_unit"] == "BASE"
    assert row["symbols"]["contract_type"] == "spot"
    writer.close()


def test_derivative_columns_are_passed_through(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_trade(
        _trade(
            id="2",
            price=83037.6,
            amount=0.1305,
            size_native=108.4,
            size_unit="CONTRACTS",
            contract_size=100.0,
            contract_type="inverse",
            notional_usd=10840.0,
        )
    )
    row = _last_row(mock_connect)
    assert row["columns"]["size"] == 0.1305
    assert row["columns"]["size_native"] == 108.4
    assert row["columns"]["contract_size"] == 100.0
    assert row["columns"]["notional_usd"] == 10840.0
    assert row["symbols"]["size_unit"] == "CONTRACTS"
    assert row["symbols"]["contract_type"] == "inverse"
    writer.close()


def test_missing_trade_id_gets_a_unique_synthetic_id(mock_connect):
    """trades is deduplicated on trade_id; a NULL id would merge distinct trades."""
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_trade(_trade())  # no id key
    writer.write_trade(_trade(id=None))
    writer.write_trade(_trade(id=""))
    ids = _written_trade_ids(mock_connect.return_value.sender.return_value)
    assert len(ids) == 3 and len(set(ids)) == 3
    assert all(i.startswith("rx-") for i in ids)
    writer.close()


def test_write_row_converts_numpy_scalars_and_skips_none(mock_connect):
    import numpy as np

    writer = QuestDBWriter(host="questdb", verbose=False)
    assert writer.write_row(
        "perps_liquidity",
        symbols={"exchange": "DERIBIT"},
        columns={"mid": np.float64(100.5), "bid_levels": np.int64(7), "buy_slip_bps_1m": None},
        timestamp=1_700_000_000.5,
    )
    row = mock_connect.return_value.sender.return_value.row.call_args
    columns = row.kwargs["columns"]
    assert columns == {"mid": 100.5, "bid_levels": 7}
    assert type(columns["mid"]) is float and type(columns["bid_levels"]) is int
    assert row.args == ("perps_liquidity",)
    writer.close()


def test_close_waits_for_acks_and_releases_connection(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    db = mock_connect.return_value
    sender = db.sender.return_value
    writer.close()
    sender.flush.assert_called_with(wait=True)
    sender.__exit__.assert_called_once()
    db.close.assert_called_once()
    writer.close()  # idempotent
    db.close.assert_called_once()


def test_error_handler_does_not_reference_the_writer(mock_connect):
    """A handler holding the writer forms a cycle that breaks interpreter shutdown."""
    import gc

    writer = QuestDBWriter(host="questdb", verbose=False)
    handler = writer._error_handler
    referents = gc.get_referents(handler) + [c.cell_contents for c in handler.__closure__]
    assert not any(r is writer for r in referents)
    writer.close()


def test_rejections_are_counted(mock_connect, capsys):
    writer = QuestDBWriter(host="questdb", verbose=False)
    assert writer.rejections == 0
    writer._error_handler("SCHEMA_MISMATCH: column price")
    assert writer.rejections == 1
    assert "SCHEMA_MISMATCH" in capsys.readouterr().out
    writer.close()


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])


def test_orderbook_symbol_override(mock_connect):
    from collections import OrderedDict
    from types import SimpleNamespace

    writer = QuestDBWriter(host="questdb", verbose=False)
    book = SimpleNamespace(
        exchange="HYPERLIQUID",
        symbol="BTC-USD-PERP",
        timestamp=1_700_000_000.5,
        book=SimpleNamespace(bids=OrderedDict({100.0: 1.0}), asks=OrderedDict({101.0: 1.0})),
    )
    assert writer.write_orderbook(book, 1_700_000_000.6, depth=5, symbol="BTC-USDC-PERP")
    row = mock_connect.return_value.sender.return_value.row.call_args.kwargs
    assert row["symbols"] == {"exchange": "HYPERLIQUID", "symbol": "BTC-USDC-PERP"}
    writer.close()


def test_trade_is_stamped_by_the_writer_and_keeps_receipt_and_exchange_time(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_trade(
        _trade(id="t1", timestamp=1_700_000_000.5, receipt_timestamp=1_700_000_000.75)
    )
    row = _last_row(mock_connect)
    # designated: the writer's stamp (now), the receipt time is its own column
    assert abs(row["at"].value - time.time_ns()) < 5_000_000_000
    assert row["columns"]["receipt_timestamp"].value // 1000 == 1_700_000_000_750_000
    assert row["columns"]["exchange_timestamp"].value // 1000 == 1_700_000_000_500_000
    # a feed without its own time still gets a row
    writer.write_trade(_trade(id="t2", timestamp=None, receipt_timestamp=1_700_000_001.0))
    row = _last_row(mock_connect)
    assert row["columns"]["receipt_timestamp"].value // 1000 == 1_700_000_001_000_000
    assert "exchange_timestamp" not in row["columns"]
    writer.close()


def test_replayed_trades_are_dropped_but_distinct_ones_are_kept(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    sender = mock_connect.return_value.sender.return_value
    writer.write_trade(_trade(id="9", receipt_timestamp=1_700_000_000.6))
    writer.write_trade(_trade(id="9", receipt_timestamp=1_700_000_050.0))  # replay, new receipt
    writer.write_trade(_trade(id="10", receipt_timestamp=1_700_000_050.1))
    writer.write_trade(_trade(id="9", exchange="COINBASE"))  # same id, other venue: distinct
    assert _written_trade_ids(sender) == ["9", "10", "9"]
    assert writer.replays_skipped == 1
    writer.close()


def test_seed_seen_trades_loads_recent_ids(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.execute_sql = lambda sql: {
        "dataset": [["COINBASE", "BTC-USD", "77"], ["KRAKEN", "ETH-USD", 5]]
    }
    assert writer.seed_seen_trades() == 2
    sender = mock_connect.return_value.sender.return_value
    writer.write_trade(_trade(id="77", exchange="COINBASE", symbol="BTC-USD"))
    writer.write_trade(_trade(id="5", exchange="KRAKEN", symbol="ETH-USD"))  # int ids are strings
    assert sender.row.call_count == 0 and writer.replays_skipped == 2
    writer.close()


def test_seed_query_is_limited_to_the_given_exchanges_and_newest_ids_per_symbol(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    sql = []
    writer.execute_sql = lambda q: sql.append(q) or {"dataset": []}
    writer.seed_seen_trades(exchanges=["DERIBIT", "O'KX"], per_key=123)
    assert "exchange IN ('DERIBIT','O''KX')" in sql[0]
    assert "PARTITION BY exchange, symbol" in sql[0] and "rn <= 123" in sql[0]
    assert "-6, now()" in sql[0] and "LIMIT 500000" in sql[0]
    writer.close()


def _seed_rows(n_per_symbol, symbols, hours_back_oldest, now_ns):
    """Rows as the seed query returns them (exchange, symbol, id, ns), newest first."""
    step = int(hours_back_oldest * 3.6e12 / n_per_symbol)
    return [
        ["DERIBIT", sym, f"{sym}-{i}", now_ns - i * step]
        for i in range(n_per_symbol)
        for sym in symbols
    ]


def test_seed_logs_the_effective_window_when_the_global_cap_truncates(mock_connect, capsys):
    writer = QuestDBWriter(host="questdb", verbose=False)
    rows = _seed_rows(50, ["A", "B"], 0.5, time.time_ns())  # 100 rows reach back ~0.5 h
    writer.execute_sql = lambda q: {"dataset": rows}
    assert writer.seed_seen_trades(limit=100) == 100
    out = capsys.readouterr().out
    assert "WARNING" in out and "truncated" in out and "covers the last 0.49" in out
    assert "not 6 h" in out
    writer.close()


def test_seed_logs_symbols_cut_by_the_per_symbol_bound(mock_connect, capsys):
    writer = QuestDBWriter(host="questdb", verbose=False)
    busy = _seed_rows(40, ["BUSY"], 1.0, time.time_ns())  # hits per_key=40 within ~1 h
    quiet = [["DERIBIT", "QUIET", "q1", time.time_ns() - int(5 * 3.6e12)]]
    writer.execute_sql = lambda q: {"dataset": busy + quiet}
    assert writer.seed_seen_trades(per_key=40) == 41
    out = capsys.readouterr().out
    assert "1 of 2 symbols hold more than 40 trades in 6 h" in out and "WARNING" not in out
    writer.close()


def test_seed_is_silent_when_the_whole_window_fits(mock_connect, capsys):
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.execute_sql = lambda q: {"dataset": _seed_rows(5, ["A"], 5.0, time.time_ns())}
    assert writer.seed_seen_trades() == 5
    assert capsys.readouterr().out == ""
    writer.close()


def test_seed_failure_is_not_fatal(mock_connect, capsys):
    writer = QuestDBWriter(host="questdb", verbose=False)

    def boom(sql):
        raise OSError("down")

    writer.execute_sql = boom
    assert writer.seed_seen_trades() == 0
    assert "Could not seed" in capsys.readouterr().out
    writer.close()


def _book():
    from collections import OrderedDict
    from types import SimpleNamespace

    return SimpleNamespace(
        exchange="KRAKEN",
        symbol="BTC-USD",
        timestamp=1_700_000_000.5,
        book=SimpleNamespace(bids=OrderedDict({100.0: 1.0}), asks=OrderedDict({101.0: 1.0})),
    )


def test_orderbook_gets_a_writer_stamp_and_keeps_receipt_and_exchange_time(mock_connect):
    from questdb import ServerTimestamp

    writer = QuestDBWriter(host="questdb", verbose=False)
    assert writer.write_orderbook(_book(), 1_700_000_000.9, depth=5)
    row = _last_row(mock_connect)
    assert row["at"] is not ServerTimestamp  # the writer stamps (QUESTDB_SERVER_TS=1 opts out)
    assert abs(row["at"].value - time.time_ns()) < 5_000_000_000
    assert row["columns"]["receipt_timestamp"].value // 1000 == 1_700_000_000_900_000
    assert row["columns"]["exchange_timestamp"].value // 1000 == 1_700_000_000_500_000
    writer.close()


def test_orderbook_server_timestamp_is_an_explicit_opt_in(mock_connect, monkeypatch):
    from questdb import ServerTimestamp

    writer = QuestDBWriter(host="questdb", verbose=False, server_timestamps=True)
    assert writer.write_orderbook(_book(), 1_700_000_000.9, depth=5)
    assert _last_row(mock_connect)["at"] is ServerTimestamp
    writer.close()
    assert QuestDBWriter(host="questdb", verbose=False).server_timestamps is False
    monkeypatch.setenv("QUESTDB_SERVER_TS", "1")
    assert QuestDBWriter(host="questdb", verbose=False).server_timestamps is True


def test_trades_never_use_the_server_timestamp(mock_connect):
    from questdb import ServerTimestamp

    writer = QuestDBWriter(host="questdb", verbose=False, server_timestamps=True)
    writer.write_trade(_trade(id="x1", receipt_timestamp=1_700_000_000.75))
    assert _last_row(mock_connect)["at"] is not ServerTimestamp  # DEDUP keys on timestamp
    writer.close()


def test_stamps_are_strictly_increasing_across_all_three_tables(mock_connect):
    """One counter: even with a frozen (or backwards) clock, every row gets a larger stamp."""
    writer = QuestDBWriter(host="questdb", verbose=False)
    times = iter([1000, 1000, 1000, 900, 5000, 5000])
    writer._time_ns = lambda: next(times)
    writer.write_trade_fields("KRAKEN", "BTC-USD", "buy", 1.0, 1.0, "a", None, 1.7e9)
    writer.write_bbo("KRAKEN", "BTC-USD", 1.0, 1.0, 2.0, 1.0, None, 1.7e9)
    writer.write_orderbook_arrays("KRAKEN", "BTC-USD", [[1.0], [1.0]], [[2.0], [1.0]], 1.7e9)
    writer.write_trade_fields("KRAKEN", "BTC-USD", "buy", 1.0, 1.0, "b", None, 1.7e9)
    writer.write_bbo("KRAKEN", "BTC-USD", 1.0, 1.0, 2.0, 1.0, None, 1.7e9)
    rows = mock_connect.return_value.sender.return_value.row.call_args_list
    stamps = [c.kwargs["at"].value for c in rows]
    assert stamps == [1000, 1001, 1002, 1003, 5000]
    writer.close()


def test_a_failed_row_does_not_mark_the_trade_id_seen(mock_connect):
    """Audit L1: the id is remembered only once the sender accepted the row."""
    writer = QuestDBWriter(host="questdb", verbose=False)
    sender = mock_connect.return_value.sender.return_value
    sender.row.side_effect = [RuntimeError("boom"), None]
    assert writer.write_trade(_trade(id="f1")) is False  # logged, not raised
    assert writer.write_trade(_trade(id="f1")) is True  # the retry is not taken for a replay
    assert writer.replays_skipped == 0
    assert writer.write_trade(_trade(id="f1")) is False  # now it is one
    assert writer.replays_skipped == 1
    writer.close()


def test_bbo_row_goes_to_the_bbo_table_with_a_writer_stamp(mock_connect):
    from questdb import ServerTimestamp

    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_bbo(
        "HYPERLIQUID", "BTC-USDC-PERP", 100.0, 1.5, 101.0, 2.5, 1_700_000_000.5, 1_700_000_000.9
    )
    row = _last_row(mock_connect)
    call = mock_connect.return_value.sender.return_value.row.call_args
    assert call.args[0] == "bbo"
    assert row["at"] is not ServerTimestamp
    assert row["symbols"] == {"exchange": "HYPERLIQUID", "symbol": "BTC-USDC-PERP"}
    cols = row["columns"]
    assert (cols["bid"], cols["bid_size"], cols["ask"], cols["ask_size"]) == (
        100.0,
        1.5,
        101.0,
        2.5,
    )
    assert cols["receipt_timestamp"].value // 1000 == 1_700_000_000_900_000
    assert cols["exchange_timestamp"].value // 1000 == 1_700_000_000_500_000
    writer.close()


def test_last_row_is_flushed_by_timer_even_if_no_row_follows(mock_connect):
    """The SDK checks its auto-flush interval only when a row is appended."""
    import asyncio

    writer = QuestDBWriter(
        host="questdb", verbose=False, auto_flush_interval_ms=20, flush_mode="interval"
    )
    sender = mock_connect.return_value.sender.return_value

    async def run():
        writer.write_trade(_trade(id="solo"))
        assert sender.flush.call_count == 0  # not yet
        await asyncio.sleep(0.15)

    asyncio.run(run())
    assert sender.flush.call_count == 1
    assert writer._flush_armed is False
    writer.close()


def test_burst_arms_a_single_flush_and_sync_callers_arm_none(mock_connect):
    import asyncio

    writer = QuestDBWriter(
        host="questdb", verbose=False, auto_flush_interval_ms=20, flush_mode="interval"
    )
    sender = mock_connect.return_value.sender.return_value
    writer.write_trade(_trade(id="sync"))  # no running loop: nothing armed
    assert writer._flush_armed is False

    async def run():
        for i in range(25):
            writer.write_trade(_trade(id=f"b{i}"))
        await asyncio.sleep(0.15)

    asyncio.run(run())
    assert sender.flush.call_count == 1
    writer.close()


def test_spot_quote_lands_in_bbo_with_writer_stamp_and_receipt_timestamp(mock_connect):
    from questdb import ServerTimestamp

    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_quote(
        "COINBASE", "BTC-USD", 100.0, 0.5, 101.0, None, 1_700_000_000.5, 1_700_000_000.9
    )
    row = _last_row(mock_connect)
    call = mock_connect.return_value.sender.return_value.row.call_args
    assert call.args[0] == "bbo"
    assert row["at"] is not ServerTimestamp
    assert row["symbols"] == {"exchange": "COINBASE", "symbol": "BTC-USD"}
    cols = row["columns"]
    assert (cols["bid"], cols["bid_size"], cols["ask"]) == (100.0, 0.5, 101.0)
    assert "ask_size" not in cols  # a ticker without sizes leaves them NULL
    assert "receipt_timestamp" in cols and "exchange_timestamp" in cols
    writer.close()


def test_spot_quote_with_server_timestamps_opt_in(mock_connect):
    from questdb import ServerTimestamp

    writer = QuestDBWriter(host="questdb", verbose=False, server_timestamps=True)
    writer.write_quote("KRAKEN", "BTC-USD", 1.0, 1.0, 2.0, 1.0, None, 1_700_000_000.9)
    assert _last_row(mock_connect)["at"] is ServerTimestamp
    writer.close()


# ---- golden rows: the dict path and the ingest fast path store the same trade ------------------


def test_trade_fast_path_and_dict_path_write_the_same_row(mock_connect):
    fast = QuestDBWriter(host="questdb", verbose=False)
    fast.write_trade_fields("KRAKEN", "ETH-USD", "sell", 2000.0, 1.5, 42, 1_700_000_000.5, 1.7e9)
    a = _last_row(mock_connect)
    slow = QuestDBWriter(host="questdb", verbose=False)
    slow.write_trade(
        {
            "exchange": "KRAKEN",
            "symbol": "ETH-USD",
            "side": "sell",
            "price": 2000.0,
            "amount": 1.5,
            "id": 42,
            "timestamp": 1_700_000_000.5,
            "receipt_timestamp": 1.7e9,
        }
    )
    b = _last_row(mock_connect)
    assert repr(sorted(a["columns"].items())) == repr(sorted(b["columns"].items()))
    assert a["symbols"] == b["symbols"]
    assert b["at"].value > a["at"].value  # each row gets the next stamp
    assert a["columns"]["notional_usd"] == 3000.0 == a["columns"]["price"] * a["columns"]["size"]
    assert a["columns"]["trade_id"] == "42"
    assert a["symbols"]["size_unit"] == "BASE" and a["symbols"]["contract_type"] == "spot"
    assert a["columns"]["contract_size"] == 1.0 and a["columns"]["size_native"] == 1.5
    fast.close()
    slow.close()


def test_claim_trade_id_substitutes_unique_ids_and_drops_replays(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    first = writer._claim_trade_id("X", "BTC-USD", None)
    second = writer._claim_trade_id("X", "BTC-USD", "")
    assert first.startswith("rx-") and second.startswith("rx-") and first != second
    assert writer._claim_trade_id("X", "BTC-USD", 7) == "7"
    assert writer._claim_trade_id("X", "BTC-USD", "7") is None  # replay, whatever the type
    assert writer._claim_trade_id("Y", "BTC-USD", 7) == "7"  # per exchange
    assert writer.replays_skipped == 1
    writer.close()


def test_derivative_trade_keeps_the_venues_own_size_and_notional(mock_connect):
    writer = QuestDBWriter(host="questdb", verbose=False)
    writer.write_trade(
        {
            "exchange": "DERIBIT",
            "symbol": "BTC-USD-PERP",
            "side": "buy",
            "price": 80_000.0,
            "amount": 0.125,
            "size_native": 10_000.0,
            "size_unit": "USD",
            "contract_size": 1.0,
            "contract_type": "inverse",
            "notional_usd": 10_000.0,
            "id": "d1",
            "timestamp": None,
            "receipt_timestamp": 1.7e9,
        }
    )
    row = _last_row(mock_connect)
    assert row["columns"]["size_native"] == 10_000.0
    assert row["columns"]["notional_usd"] == 10_000.0 == 80_000.0 * 0.125
    assert row["symbols"]["size_unit"] == "USD" and row["symbols"]["contract_type"] == "inverse"
    assert "exchange_timestamp" not in row["columns"]
    writer.close()


def test_orderbook_arrays_row_has_writer_stamp_and_receipt(mock_connect):
    import numpy as np
    from questdb import ServerTimestamp

    writer = QuestDBWriter(host="questdb", verbose=False)
    bids = np.array([[1.0, 0.5], [2.0, 3.0]])
    writer.write_orderbook_arrays("KRAKEN", "BTC-USD", bids, bids, 1.7e9, 1.7e9 - 1)
    row = _last_row(mock_connect)
    assert row["at"] is not ServerTimestamp
    assert set(row["columns"]) == {"bids", "asks", "receipt_timestamp", "exchange_timestamp"}
    assert row["symbols"] == {"exchange": "KRAKEN", "symbol": "BTC-USD"}
    writer.write_orderbook_arrays("KRAKEN", "BTC-USD", bids, bids, 1.7e9)
    assert "exchange_timestamp" not in _last_row(mock_connect)["columns"]
    writer.close()


def test_extract_book_handles_plain_dicts_and_depth():
    from types import SimpleNamespace

    book = SimpleNamespace(
        book=SimpleNamespace(bids={100.0: 1.0, 99.0: 2.0, 98.0: 3.0}, asks={101.0: 1.0, 102.0: 2.0})
    )
    bids, asks = QuestDBWriter.extract_book(book, depth=2)
    assert bids.tolist() == [[100.0, 99.0], [1.0, 2.0]]
    assert asks.tolist() == [[101.0, 102.0], [1.0, 2.0]]
    bids, _ = QuestDBWriter.extract_book(book, depth=0)  # 0 = whole side
    assert bids.shape == (2, 3)
    bids, _ = QuestDBWriter.extract_book(book, size_fn=lambda p, s: s * 10)
    assert bids[1].tolist() == [10.0, 20.0, 30.0]


def test_default_host_follows_env(monkeypatch):
    from questdb_writer import default_host

    monkeypatch.delenv("QUESTDB_HOST", raising=False)
    monkeypatch.delenv("IS_DOCKER", raising=False)
    assert default_host() == "127.0.0.1"
    monkeypatch.setenv("IS_DOCKER", "1")
    assert default_host() == "questdb"
    monkeypatch.setenv("QUESTDB_HOST", "qdb.example")
    assert default_host() == "qdb.example"


def test_seed_query_filters_venues_and_quotes():
    from trade_seed import seed_query

    q = seed_query(6, 500, ["DERIBIT", "O'KX"], 20)
    assert "exchange IN ('DERIBIT','O''KX')" in q
    assert "rn <= 20" in q and "LIMIT 500" in q and "dateadd('h', -6, now())" in q
    assert "exchange IN" not in seed_query(6, 500, None, 20)


# ---------------------------------------------------------------------------
# adaptive flush: leading edge after a quiet gap, then at most one flush per interval
# ---------------------------------------------------------------------------


class _FakeLoop:
    """call_soon / call_later recorder driven by a fake clock."""

    def __init__(self):
        self.now = 1000.0
        self.pending = []  # (due, seq, fn)
        self._seq = 0

    def call_soon(self, fn):
        self.call_later(0, fn)

    def call_later(self, delay, fn):
        self._seq += 1
        self.pending.append((self.now + delay, self._seq, fn))

    def advance(self, to):
        """Run due callbacks in order up to time `to`."""
        while True:
            due = sorted(p for p in self.pending if p[0] <= to)
            if not due:
                break
            item = due[0]
            self.pending.remove(item)
            self.now = max(self.now, item[0])
            item[2]()
        self.now = to


def _adaptive(mock_connect, monkeypatch, mode="adaptive", interval_ms=50):
    import asyncio

    writer = QuestDBWriter(
        host="questdb", verbose=False, auto_flush_interval_ms=interval_ms, flush_mode=mode
    )
    loop = _FakeLoop()
    writer._clock = lambda: loop.now
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
    sender = mock_connect.return_value.sender.return_value
    flushes = []
    sender.flush.side_effect = lambda *a, **k: flushes.append(round(loop.now - 1000.0, 6))
    return writer, loop, flushes


def test_adaptive_disables_the_sdk_interval_and_interval_mode_keeps_it(mock_connect):
    w = QuestDBWriter(host="questdb", verbose=False, flush_mode="adaptive")
    assert w.conf == "ws::addr=questdb:9000;auto_flush_interval=off;"
    w.close()
    w = QuestDBWriter(host="questdb", verbose=False, flush_mode="interval")
    assert w.conf == "ws::addr=questdb:9000;auto_flush_interval=50;"
    w.close()


def test_flush_mode_default_env_and_validation(mock_connect, monkeypatch):
    monkeypatch.delenv("QUESTDB_FLUSH_MODE", raising=False)
    assert QuestDBWriter(host="questdb", verbose=False).flush_mode == "adaptive"
    monkeypatch.setenv("QUESTDB_FLUSH_MODE", "Interval")
    assert QuestDBWriter(host="questdb", verbose=False).flush_mode == "interval"
    monkeypatch.setenv("QUESTDB_FLUSH_MODE", "")
    assert QuestDBWriter(host="questdb", verbose=False).flush_mode == "adaptive"
    import pytest

    with pytest.raises(ValueError):
        QuestDBWriter(host="questdb", verbose=False, flush_mode="eager")


def test_adaptive_isolated_row_is_flushed_immediately(mock_connect, monkeypatch):
    w, loop, flushes = _adaptive(mock_connect, monkeypatch)
    w.write_trade(_trade(id="a"))
    loop.advance(loop.now + 0.0001)  # the next loop iteration, not the 50 ms interval
    assert flushes == [0.0]
    # a second isolated row after a quiet gap again goes at once
    loop.advance(loop.now + 1.0)
    w.write_trade(_trade(id="b"))
    loop.advance(loop.now + 0.0001)
    assert len(flushes) == 2
    w.close()


def test_adaptive_rows_of_one_tick_share_one_flush(mock_connect, monkeypatch):
    w, loop, flushes = _adaptive(mock_connect, monkeypatch)
    for i in range(5):
        w.write_trade(_trade(id=f"t{i}"))
    loop.advance(loop.now + 0.2)
    assert flushes == [0.0]
    w.close()


def test_adaptive_burst_is_one_immediate_flush_then_one_per_interval(mock_connect, monkeypatch):
    w, loop, flushes = _adaptive(mock_connect, monkeypatch)
    t0 = loop.now
    # a row every 5 ms for 300 ms
    for k in range(60):
        loop.advance(t0 + k * 0.005)
        w.write_trade(_trade(id=f"r{k}"))
    loop.advance(t0 + 1.0)
    assert flushes[0] == 0.0
    gaps = [b - a for a, b in zip(flushes, flushes[1:])]
    assert all(g >= 0.05 - 1e-9 for g in gaps), gaps  # never faster than one per interval
    assert all(g <= 0.05 + 0.005 + 1e-9 for g in gaps[:-1]), gaps  # and no longer wait than it
    assert len(flushes) <= 1 + 300 // 50 + 1
    w.close()


def test_adaptive_trailing_row_is_flushed_at_last_flush_plus_interval(mock_connect, monkeypatch):
    w, loop, flushes = _adaptive(mock_connect, monkeypatch)
    w.write_trade(_trade(id="lead"))
    loop.advance(loop.now + 0.01)  # leading flush at t=0
    w.write_trade(_trade(id="trail"))  # 10 ms later: must wait until 50 ms after the last flush
    loop.advance(loop.now + 0.039)
    assert flushes == [0.0]
    loop.advance(loop.now + 0.002)
    assert flushes == [0.0, 0.05]
    w.close()


def test_adaptive_explicit_flush_counts_as_the_last_flush(mock_connect, monkeypatch):
    w, loop, flushes = _adaptive(mock_connect, monkeypatch)
    w.write_trade(_trade(id="x"))
    w.flush()
    loop.advance(loop.now + 0.001)
    w.write_trade(_trade(id="y"))  # 1 ms after an explicit flush: not a leading edge
    loop.advance(loop.now + 0.01)
    assert len(flushes) == 2  # explicit + the timed one that was already armed for x
    w.close()


def test_interval_mode_waits_a_full_interval_even_after_a_quiet_gap(mock_connect, monkeypatch):
    w, loop, flushes = _adaptive(mock_connect, monkeypatch, mode="interval")
    loop.advance(loop.now + 10)
    w.write_trade(_trade(id="a"))
    loop.advance(loop.now + 0.049)
    assert flushes == []
    loop.advance(loop.now + 0.002)
    assert flushes == [10.05]
    w.close()


def test_adaptive_calls_the_after_flush_hook(mock_connect, monkeypatch):
    w, loop, flushes = _adaptive(mock_connect, monkeypatch)
    acks = []
    w.after_flush = lambda: acks.append(1)
    w.write_trade(_trade(id="a"))
    loop.advance(loop.now + 0.001)
    assert acks == [1]
    w.close()
