"""
Deephaven notebook: static Orderbooks snapshot from QuestDB

This notebook reads orderbook data from the QuestDB materialized view
orderbooks_1s (1-second snapshots) and creates Deephaven tables for analysis.

Data source: orderbooks_1s (materialized view with 1s sampling)

Tables created:
- orderbooks_static: orderbook snapshots with price and size arrays (1-second resolution,
  static snapshot; the live table is 'orderbooks')
- orderbooks_<base>: one table per spot ticker of config/feeds.yaml (orderbooks_btc, ...)

qdb.get_orderbooks splits the stored bids/asks (2D arrays [[prices...], [sizes...]]) into the
columns bid_prices, bid_sizes, ask_prices, ask_sizes.
"""

import importlib

import feeds_config
import qdb

importlib.reload(qdb)


# Load recent orderbook snapshots from QuestDB with full 2D array data
orderbooks_static = qdb.get_orderbooks(last_n=10)

# Create filtered tables
for _symbol in feeds_config.load().spot_symbols():
    globals()[f"orderbooks_{_symbol.split('-')[0].lower()}"] = orderbooks_static.where(
        f"symbol == `{_symbol}`"
    )

# Latest snapshot per exchange/symbol (doesn't render because of arrays)
# orderbooks_latest = orderbooks_static.last_by(["exchange", "symbol"])
