# Whole `trades` table in Deephaven, any size, exact, pushed (qdb.pubsub plugin).
#
#   positions are segments over QuestDB: history and anything older than a few hundred ms is
#   re-read on demand (one query per page), the live tail is served from RAM, late rows are
#   appended (never dropped). New rows appear ~settle after their timestamp; settle adapts to
#   the measured arrival lag (p99), typically 20-100 ms here.
#
#   exec(open('/data/storage/notebooks/examples/trades_live_hybrid.py').read())

from qdb_hybrid import create_hybrid_table, get_hybrid_backend, stop_hybrid

trades_all = create_hybrid_table("trades")  # history_seconds=None: the whole table

# Current value per dedup key (applies pushed updates), newest first.
trades = (
    trades_all.last_by(["timestamp", "exchange", "symbol", "trade_id"])
    .sort_descending(order_by=["timestamp"])
    .update_view(["latency_seconds = diffNanos(timestamp, now()) / 1e9"])
)

if False:
    print(get_hybrid_backend("trades").stats())  # size, settle, late/hot/pending rows, retries
    stop_hybrid()
