# Live trades pushed from QuestDB (qdb.pubsub plugin) into Deephaven via TableDataService.
#
# Compared with trades_live_via_questdb_wal.py (polls every 50 ms, shows rows 0.3 s after their
# timestamp, drops rows later than that): rows arrive milliseconds after QuestDB applies them,
# late rows are appended rather than dropped, and QuestDB's DEDUP has already removed re-sends.
#
#   exec(open('/data/storage/notebooks/examples/trades_live_via_pubsub.py').read())

from qdb_pubsub import create_pubsub_table, get_pubsub_backend, stop_pubsub

# Append-only change log: snapshot of the last 15 minutes, then every applied row.
trades_log = create_pubsub_table("trades", history="15m")

# Current value per dedup key (applies qdb_op = 1 updates), newest first.
trades = (
    trades_log.last_by(["timestamp", "exchange", "symbol", "trade_id"])
    .sort_descending(order_by=["timestamp"])
    .update_view(["latency_seconds = diffNanos(timestamp, now()) / 1e9"])
)

if False:
    b = get_pubsub_backend("trades")
    print(b.log.size, b.seq_txn, b.resubscribes, b.skipped_on_reconnect)
    stop_pubsub()
