"""
QuestDB push subscriptions as Deephaven tables, ingested in Java (qdb-deephaven-push plugin).

    from qdb_java import push_table
    trades = push_table("trades")                           # last 200k rows, ticking
    log = push_table("trades", capacity=None)               # append-only, everything since start
    blink = push_table("trades", capacity=0)                # blink: only this cycle's rows
    btc = push_table("bbo", symbols=["BTC-USD", "BTC-USDT"])   # only these symbols (filtered in QuestDB)

No Python on the data path: the plugin's Java thread decodes QWP batches into Deephaven chunks
and asks the update graph for an immediate cycle, so rows tick a few ms after QuestDB pushes them
(independent of PeriodicUpdateGraph.targetCycleDurationMillis). QuestDB's DEDUP has already
dropped exact re-sends; updates arrive as new rows (qdb_op = 1): use last_by(keys).
"""

import json
import os

import jpy
from deephaven.table import Table

_QuestDb = jpy.get_type("qdb.deephaven.QuestDb")

DEFAULT_HOST = "questdb"
DEFAULT_PORT = 9010


def push_table(
    table_name,
    snapshot="15m",
    capacity=200_000,
    host=DEFAULT_HOST,
    port=DEFAULT_PORT,
    symbols=None,
    symbol_column="symbol",
):
    """Ticking table of `table_name`.

    snapshot: initial rows ("30s", "15m", "2h", "1d", "ALL", "SINCE <ticks>", or None)
    capacity: rows kept (ring table); None = append-only (grows), 0 = blink table
    symbols: only rows whose `symbol_column` (a SYMBOL column) is one of these; QuestDB filters
        before sending, so a few symbols out of thousands cost a few symbols' worth of traffic
    """
    where = None  # the Java side builds the same WHERE clause as qdb_auth.symbol_filter
    if symbols:
        vals = [symbols] if isinstance(symbols, str) else list(symbols)
        where = _QuestDb.symbolFilter(
            symbol_column, jpy.array("java.lang.String", [str(v) for v in vals])
        )
    if capacity is None:
        return Table(j_table=_QuestDb.appendOnly(host, port, table_name, snapshot, where))
    if capacity == 0:
        return Table(j_table=_QuestDb.blink(host, port, table_name, snapshot, where))
    return Table(j_table=_QuestDb.ring(host, port, table_name, snapshot, int(capacity), where))


def stats():
    """rows, batches, resubscribes and resume de-duplication per subscription"""
    return _QuestDb.stats()


def close_all():
    _QuestDb.closeAll()


# Tables whose designated timestamp is stamped by one writer in commit order (server timestamps): settle 0.
# Add trades / perps_liquidity here once ingest/trades-writer (one strictly increasing writer clock) is deployed.
# Override without editing: `qdb_java.WRITER_STAMPED |= {"trades"}` before create, or env QDB_WRITER_STAMPED
# (comma separated, replaces the default set).
# trades and perps_liquidity join once branch ingest/trades-writer is deployed (default unchanged until then).
WRITER_STAMPED = set(
    t.strip()
    for t in os.environ.get("QDB_WRITER_STAMPED", "orderbooks,bbo").split(",")
    if t.strip()
)
CLIENT_STAMPED_SETTLE_MS = (
    300  # >= the measured lateness of client-stamped tables (trades: ~0.1 s max)
)


class TdsTable(Table):
    """A Java TDS table; `.stats()` returns the per-table counters as a dict."""

    def __init__(self, j_tds):
        super().__init__(j_table=j_tds.table())
        self._j_tds = j_tds

    def stats(self):
        return json.loads(self._j_tds.statsJson())


def tds_table(
    table_name,
    history_seconds=600,
    settle_ms=None,
    hot_rows=200_000,
    host=DEFAULT_HOST,
    http_port=9000,
    port=DEFAULT_PORT,
    symbols=None,
    symbol_column="symbol",
    progress=True,
    key_horizon_seconds=6 * 3600,
    max_late_rows=1_000_000,
    safety_net=True,
    settle_cap_ms=2000,
):
    """`table_name` as a Java TableDataService table: `history_seconds` of history (None = the whole table)
    counted once (pinned to one QuestDB transaction) and paged from QuestDB, then every pushed row appended
    the moment it is received (folded on the receiving thread, tail served from RAM).

    settle_ms: None = 0 for WRITER_STAMPED tables, CLIENT_STAMPED_SETTLE_MS otherwise. A safety net raises it
        (up to settle_cap_ms, logged) when rows keep arriving late.
    symbols: only these values of `symbol_column` (filtered in QuestDB: stream, history counts, pages).
    progress: ask for PROGRESS markers (cold page reads stop waiting as soon as the stream caught up; ignored
        by a plugin without them).
    key_horizon_seconds: how far back late upserts can be decided (DEDUP tables); older ones fail the table
        with a "resync" error.
    Needs `qdb-deephaven-tds.jar`. Returns the same table on a re-run. `.stats()` gives size, late_rows,
    unattributed, unresolved_keys, lag_ms, settle_ms, ... as a dict."""
    if settle_ms is None:
        settle_ms = 0 if table_name in WRITER_STAMPED else CLIENT_STAMPED_SETTLE_MS
    Long = jpy.get_type("java.lang.Long")
    opts = jpy.get_type("java.util.HashMap")()
    opts.put("history_seconds", Long(-1 if history_seconds is None else int(history_seconds)))
    opts.put("settle_ms", Long(int(settle_ms)))
    opts.put("hot_rows", Long(int(hot_rows)))
    opts.put("progress", "true" if progress else "false")
    opts.put("key_horizon_seconds", Long(int(key_horizon_seconds)))
    opts.put("max_late_rows", Long(int(max_late_rows)))
    opts.put("safety_net", "true" if safety_net else "false")
    opts.put("settle_cap_ms", Long(int(settle_cap_ms)))
    if symbols:
        vals = [symbols] if isinstance(symbols, str) else list(symbols)
        opts.put("symbols", jpy.array("java.lang.String", [str(v) for v in vals]))
        opts.put("symbol_column", symbol_column)
    j_tds = jpy.get_type("qdb.deephaven.tds.QuestDbTds").open(
        host, http_port, port, table_name, opts
    )
    return TdsTable(j_tds)


def tds_stats(table_name):
    """counters of the (first) running TDS table of `table_name`, as a dict"""
    return json.loads(jpy.get_type("qdb.deephaven.tds.QuestDbTds").of(table_name).statsJson())
