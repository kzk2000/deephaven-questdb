# Live trades pushed from QuestDB into Deephaven, ingested in Java (qdb-deephaven-push plugin).
#
# QuestDB applies a commit -> the qdb.pubsub plugin pushes it (QWP) -> the Java plugin writes it
# straight into Deephaven chunks and requests an immediate update cycle. Measured end to end
# (row created -> Deephaven listener): p50 ~3-7 ms with a 2-10 ms client flush; with a 100 ms
# flush the flush itself dominates (p50 ~60 ms). The ingest flushes at most every 10 ms (INGEST_FLUSH).
#
#   exec(open('/data/storage/notebooks/trades_live_push.py').read())

from qdb_live import push_table, stats

trades_log = push_table("trades", snapshot="15m", capacity=500_000)

trades = (
    trades_log.last_by(["timestamp", "exchange", "symbol", "trade_id"])
    .sort_descending(order_by=["timestamp"])
    .update_view(["latency_seconds = diffNanos(timestamp, now()) / 1e9"])
)

if False:
    print(stats())
