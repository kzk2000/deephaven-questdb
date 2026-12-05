"""
Deephaven notebook: static Orderbooks snapshot from QuestDB

This notebook reads orderbook data from the QuestDB materialized view
orderbooks_1s (1-second snapshots) and creates Deephaven tables for analysis.

Data source: orderbooks_1s (materialized view with 1s sampling)

Tables created:
- orderbooks_static: orderbook snapshots with price and size arrays (1-second resolution,
  static snapshot; the live table is 'orderbooks')
- orderbooks_btc: Bitcoin orderbooks only

qdb.get_orderbooks splits the stored bids/asks (2D arrays [[prices...], [sizes...]]) into the
columns bid_prices, bid_sizes, ask_prices, ask_sizes.
"""

import importlib

import qdb

importlib.reload(qdb)


# Load recent orderbook snapshots from QuestDB with full 2D array data
orderbooks_static = qdb.get_orderbooks(last_n=10)

# Create filtered tables
orderbooks_btc = orderbooks_static.where("symbol == `BTC-USD`")

# Latest snapshot per exchange/symbol (doesn't render because of arrays)
# orderbooks_latest = orderbooks_static.last_by(["exchange", "symbol"])
