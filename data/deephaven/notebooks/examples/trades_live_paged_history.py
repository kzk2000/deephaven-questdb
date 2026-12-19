# Live trades as a Java TableDataService table: history paged from QuestDB, new rows pushed.
#
# REQUIREMENTS: qdb-deephaven-tds.jar on EXTRA_CLASSPATH (the compose image has it) and QuestDB
# with the pub/sub plugin on :9010.
#
# Larger-than-RAM history: only `hot_rows` are kept in memory, older rows are paged on demand.
# Re-running returns the same table.

from qdb_live import tds_table

trades = tds_table("trades", history_seconds=900)  # history_seconds=None: the whole table

# Only some symbols: filtered in QuestDB (stream, history counts and pages)
# one = tds_table("trades", symbols=["<a symbol of config/feeds.yaml>"])

# Counters: size, late_rows, lag_ms, settle_ms, ...
print(trades.stats())
