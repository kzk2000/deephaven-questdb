"""Static QuestDB snapshots as Deephaven tables: run_query, get_trades, get_candles, get_orderbooks.

Live tables are in qdb_backend / qdb_java / qdb_feed. get_engine() serves only the transport="pg"
path of qdb_backend; get_connection() only the transport="pg" path of run_query.
"""

import threading

import deephaven.arrow as dhpa
import pyarrow as pa
import pyarrow.compute as pc
import qdb_auth

# How run_query() reads QuestDB: "qwp" (Arrow over QuestDB's WebSocket protocol, the default;
# see qdb_qwp.py) or "pg" (ConnectorX over the Postgres wire, the previous path). Override per
# call (run_query(sql, transport="pg")) or globally by setting qdb.DEFAULT_TRANSPORT.
DEFAULT_TRANSPORT = "qwp"


def _deephaven_field(field):
    """Type Deephaven reads for an Arrow field: timestamp[us] -> timestamp[ns, tz=UTC] (Deephaven
    needs nanoseconds with a timezone, as qdb_backend's live tables have), large_list -> list."""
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


# Connection strings for QuestDB
# ConnectorX uses 'redshift://' protocol, psycopg2/SQLAlchemy uses 'postgresql://'
_CONNECTORX_STRING = f"redshift://admin:quest@{qdb_auth.host()}:8812/qdb"
_POSTGRES_STRING = f"postgresql+psycopg2://admin:quest@{qdb_auth.host()}:8812/qdb"

# Lazy-initialized SQLAlchemy engine (see get_engine)
_engine = None


def get_connection():
    """
    Returns the connection string for ConnectorX (the transport="pg" path of run_query).
    """
    return _CONNECTORX_STRING


def get_engine():
    """
    Returns a SQLAlchemy engine (Postgres wire) for qdb_backend.py's transport="pg" source.
    The default QWP transport does not use it.

    Creates engine lazily on first call.
    """
    global _engine
    if _engine is None:
        from sqlalchemy import create_engine

        _engine = create_engine(_POSTGRES_STRING, pool_pre_ping=True)
    return _engine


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


def _query_arrow(query, transport):
    if transport == "qwp":
        # nanosecond timestamps, SYMBOLs decoded to strings, nested arrays typed double[][]
        import qdb_qwp

        table = _qwp_reader().page_sql(query)
        hinted = qdb_qwp.with_deephaven_hints(table.schema)
        return table.cast(hinted) if hinted != table.schema else table
    if transport == "pg":
        import connectorx as cx  # only needed for the Postgres-wire path

        return cx.read_sql(get_connection(), query, return_type="arrow")
    raise ValueError(f"transport must be 'qwp' or 'pg', got {transport!r}")


def run_query(query, transport=None):
    """
    Execute a SQL query and return a Deephaven table.

    Reads Arrow from QuestDB over QWP by default (transport="pg" uses ConnectorX over the
    Postgres wire), then uses custom to_table() for proper timestamp conversion.

    Args:
        query: SQL query string
        transport: "qwp" or "pg"; defaults to qdb.DEFAULT_TRANSPORT

    Returns:
        Deephaven table
    """
    arrow_table = _query_arrow(query, transport or DEFAULT_TRANSPORT)
    return to_table(arrow_table)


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
