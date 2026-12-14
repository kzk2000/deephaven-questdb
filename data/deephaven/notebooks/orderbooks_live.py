# Live Orderbooks from QuestDB - Java TableDataService (qdb_java.tds_table)
#
# History is paged from QuestDB, every new row is pushed over QuestDB's pub/sub port (:9010) and
# appended as it arrives. bids/asks are double[][] ([[prices], [sizes]]).
#
# REQUIREMENTS: the plugin jars (qdb-deephaven-tds.jar) on EXTRA_CLASSPATH, QuestDB with the
# pub/sub plugin and an orderbooks table receiving data.
#
# Usage: run this file; it creates an 'orderbooks' table that keeps ticking.

from qdb_java import tds_table

# orderbooks has TTL 1 HOUR: QuestDB drops whole hour partitions, so start 15 min back.
HISTORY_SECONDS = globals().get("HISTORY_SECONDS", 900)

orderbooks = tds_table("orderbooks", history_seconds=HISTORY_SECONDS).sort_descending(
    order_by=["timestamp"]
)

# bids / asks arrive as double[][]. The grid shows a nested array as "[[D@3343baa0,[D@3e14f421]"
# (Java's default toString), so split each into two double[] columns, the same shape
# qdb.get_orderbooks() returns, and add best bid/ask and latency.
orderbooks = orderbooks.view(
    [
        "timestamp",
        "exchange",
        "symbol",
        "best_bid = bids[0][0]",
        "best_ask = asks[0][0]",
        "bid_prices = bids[0]",
        "bid_sizes = bids[1]",
        "ask_prices = asks[0]",
        "ask_sizes = asks[1]",
        # `timestamp` is the writer's stamp; receipt_timestamp (cryptofeed's own clock, NULL on
        # rows from before that column existed) includes the client flush delay
        "latency_seconds = diffNanos(isNull(receipt_timestamp) ? timestamp : receipt_timestamp, now()) / 1e9",
    ]
)
