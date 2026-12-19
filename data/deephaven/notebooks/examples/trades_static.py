"""
Deephaven notebook: static Trades snapshot from QuestDB

This notebook reads trade data from QuestDB and creates Deephaven tables
for analysis and visualization.

Tables created:
- trades_static: All recent trades (static snapshot; the live table is 'trades')
- trades_<base>: one table per spot ticker of config/feeds.yaml (trades_btc, trades_eth, ...)
- trades_summary: Trade count by exchange and symbol
- candles_1m: 1-minute OHLCV candles, and <base>_1m per spot ticker
"""

import importlib

import feeds_config
import qdb
from deephaven import agg

importlib.reload(qdb)


trades_static = qdb.get_trades(last_nticks=10)

# Create filtered tables
_symbols = feeds_config.load().spot_symbols()  # config/feeds.yaml
for _symbol in _symbols:
    globals()[f"trades_{_symbol.split('-')[0].lower()}"] = trades_static.where(
        f"symbol == `{_symbol}`"
    )


# Create summary tables
trades_summary = trades_static.agg_by(
    [
        agg.count_("TradeCount"),
        agg.avg("AvgPrice = price"),
        agg.sum_("TotalVolume = size"),
        agg.min_("MinPrice = price"),
        agg.max_("MaxPrice = price"),
    ],
    by=["exchange", "symbol"],
)


# Get 1-minute candles from QuestDB
candles_1m = qdb.get_candles(sample_by="1m")
for _symbol in _symbols:
    globals()[f"{_symbol.split('-')[0].lower()}_1m"] = candles_1m.where(f"symbol == `{_symbol}`")
