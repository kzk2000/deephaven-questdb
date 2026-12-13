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


def tds_table(
    table_name,
    history_seconds=600,
    settle_ms=0,
    hot_rows=200_000,
    host=DEFAULT_HOST,
    http_port=9000,
    port=DEFAULT_PORT,
):
    """`table_name` as a Java TableDataService table (spike): `history_seconds` of history paged from QuestDB,
    then every pushed row appended in arrival order the moment it is received (settle_ms=0).
    Needs `qdb-deephaven-tds.jar`. Returns the same table on a re-run."""
    opts = jpy.get_type("java.util.HashMap")()
    opts.put("history_seconds", jpy.get_type("java.lang.Long")(int(history_seconds)))
    opts.put("settle_ms", jpy.get_type("java.lang.Long")(int(settle_ms)))
    opts.put("hot_rows", jpy.get_type("java.lang.Long")(int(hot_rows)))
    return Table(
        j_table=jpy.get_type("qdb.deephaven.tds.QuestDbTds").live(
            host, http_port, port, table_name, opts
        )
    )


def tds_stats(table_name):
    return jpy.get_type("qdb.deephaven.tds.QuestDbTds").of(table_name).stats()
