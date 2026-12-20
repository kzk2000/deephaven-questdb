"""
QuestDB push subscriptions as Deephaven tables, ingested in Java (qdb-deephaven-push plugin).

    from qdb_live import push_table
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

import jpy
import qdb_auth
from deephaven.table import Table

_QuestDb = jpy.get_type("qdb.deephaven.QuestDb")

DEFAULT_HOST = qdb_auth.host()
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
    where = None  # built by the plugin (QuestDb.symbolFilter), which re-issues it on every resubscribe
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


def push_close(table_name, symbols=None, symbol_column="symbol"):
    """Close this notebook's push subscriptions of `table_name` made with the same `symbols` filter (None =
    unfiltered); subscriptions of other notebooks with another filter keep running. Returns how many closed."""
    where = None
    if symbols:
        vals = [symbols] if isinstance(symbols, str) else list(symbols)
        where = _QuestDb.symbolFilter(
            symbol_column, jpy.array("java.lang.String", [str(v) for v in vals])
        )
    return int(_QuestDb.close(table_name, where))


def push_live(table_name):
    """True while a push subscription of `table_name` is live. One that stopped for good (the
    table's schema changed: a column dropped or retyped; logged as ERROR) is closed: a notebook
    caching its push table across re-runs subscribes again when this is False."""
    return bool(_QuestDb.isLive(table_name))


def stats():
    """rows, batches, resubscribes and resume de-duplication per subscription"""
    return _QuestDb.stats()


def close_all():
    _QuestDb.closeAll()


class TdsTable(Table):
    """A Java TDS table; `.stats()` returns the per-table counters as a dict."""

    def __init__(self, j_tds):
        super().__init__(j_table=j_tds.table())
        self._j_tds = j_tds

    def stats(self):
        return json.loads(self._j_tds.statsJson())


def tds_close(table_name):
    """Fail and release the TDS tables of `table_name` (their stream, fold timer and QWP pool stop; the Deephaven
    tables built on them fail with "closed"). The next `tds_table` call starts a new one. Returns how many."""
    return int(jpy.get_type("qdb.deephaven.tds.QuestDbTds").closeTable(table_name))


def tds_table(
    table_name,
    history_seconds=600,
    settle_ms=0,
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
    **java_options,
):
    """`table_name` as a Java TableDataService table: `history_seconds` of history (None = the whole table)
    counted once (pinned to one QuestDB transaction) and paged from QuestDB, then every pushed row appended
    the moment it is received (folded on the receiving thread, tail served from RAM).

    settle_ms: 0 by default (every table is stamped by the one writer, in commit order). A safety net raises it
        (up to settle_cap_ms, logged) when rows keep arriving late.
    symbols: only these values of `symbol_column` (filtered in QuestDB: stream, history counts, pages).
    progress: ask for PROGRESS markers (cold page reads stop waiting as soon as the stream caught up; an older
        plugin without them fails the start).
    key_horizon_seconds: how far back late upserts can be decided (DEDUP tables); older ones fail the table
        with a "resync" error.
    Needs `qdb-deephaven-tds.jar`. Returns the same table on a re-run with the same arguments (every option is
    part of the key: other options start another instance, kept until `tds_close(table_name)`); a table that
    failed for good (dropped / recreated table, too many late rows) fails in Deephaven and the next call starts
    a new one. QuestDB access control: the token of QDB_TOKEN / QDB_TOKEN_FILE is sent on every connection. `.stats()` gives size, late_rows,
    unattributed, unresolved_keys, lag_ms, settle_ms, ... as a dict. Further keyword arguments are passed to
    QuestDbTds as options (e.g. page_size=65536, or stream_watermark=False only for a comparison)."""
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
    for k, v in java_options.items():
        opts.put(k, ("true" if v else "false") if isinstance(v, bool) else Long(int(v)))
    if symbols:
        vals = [symbols] if isinstance(symbols, str) else list(symbols)
        opts.put("symbols", jpy.array("java.lang.String", [str(v) for v in vals]))
        opts.put("symbol_column", symbol_column)
    j_tds = jpy.get_type("qdb.deephaven.tds.QuestDbTds").open(
        host, http_port, port, table_name, opts
    )
    return TdsTable(j_tds)
