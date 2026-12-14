"""Static QuestDB snapshots as Deephaven tables: run_query, get_trades, get_candles, get_orderbooks.

Live tables are in qdb_java (push / Java TDS) and qdb_feed (polled queries). Static reads go over
QWP only (qdb_qwp).
"""

import threading

import deephaven.arrow as dhpa
import pyarrow as pa
import pyarrow.compute as pc


def _deephaven_field(field):
    """Type Deephaven reads for an Arrow field: timestamp[us] -> timestamp[ns, tz=UTC] (Deephaven
    needs nanoseconds with a timezone, as the live tables have), large_list -> list."""
    if pa.types.is_timestamp(field.type) and field.type.unit == "us":
        return pa.field(field.name, pa.timestamp("ns", tz="UTC"))
    if pa.types.is_large_list(field.type):
        return pa.field(field.name, pa.list_(field.type.value_type))
    return field


def to_table(arrow_table):
    """Deephaven table from an Arrow table, with the column types of `_deephaven_field`."""
    fields = [_deephaven_field(f) for f in arrow_table.schema]
    columns = [
        col if new == old else pc.cast(col, new.type)
        for col, old, new in zip(arrow_table.columns, arrow_table.schema, fields)
    ]
    return dhpa.to_table(pa.table(columns, schema=pa.schema(fields)))


_reader = None
_reader_lock = threading.Lock()


def _qwp_reader():
    """Shared QWP connection (lazy; QwpReader serializes queries and reconnects once)."""
    global _reader
    with _reader_lock:
        if _reader is None:
            import qdb_qwp

            _reader = qdb_qwp.QwpReader()
        return _reader


def run_query(query):
    """
    Execute a SQL query over QWP and return a Deephaven table (nanosecond timestamps, SYMBOLs as
    strings, nested arrays typed double[][]; to_table() converts the timestamps).
    """
    import qdb_qwp

    table = _qwp_reader().page_sql(query)
    hinted = qdb_qwp.with_deephaven_hints(table.schema)
    return to_table(table.cast(hinted) if hinted != table.schema else table)


def get_trades(last_nticks=1000, verbose=False):
    query = f"""
    SELECT
        timestamp,
        exchange,
        symbol,
        price,
        size,
        side
    FROM trades
    LIMIT -{abs(last_nticks)}
    """
    if verbose:
        print(query)

    return run_query(query)


def get_candles(sample_by="5s", verbose=False):
    query = f"""
    SELECT
      timestamp                         AS ts
      , symbol
      , first(price)                    AS openp
      , min(price)                      AS lowp
      , max(price)                      AS highp
      , last(price)                     AS closep
      , sum(price * size) / sum(size)   AS vwap
      , sum(size)                       AS volume_base
      , sum(price * size)               AS volume_quote
    FROM trades
    SAMPLE BY {sample_by}
    """
    if verbose:
        print(query)

    return run_query(query)


def get_orderbooks(last_n=1000, verbose=False):
    """
    Get orderbook snapshots from QuestDB.
    Uses orderbooks_1s view (1-second sampled data, kept after the raw
    orderbooks table expires via its 1 hour TTL; the view's own TTL is 3 days).

    Args:
        last_n: Number of most recent snapshots to fetch
        verbose: Print the query

    Returns:
        Deephaven table with timestamp, exchange, symbol and the bid/ask
        price and size arrays (bid_prices, bid_sizes, ask_prices, ask_sizes)
    """
    query = f"""
    SELECT
    timestamp
    , exchange
    , symbol
    , bids[1] as bid_prices
    , bids[2] AS bid_sizes
    , asks[1] AS ask_prices
    , asks[2] AS ask_sizes
    FROM orderbooks_1s
    LIMIT -{abs(int(last_n))}
    """
    if verbose:
        print(query)

    return run_query(query)
