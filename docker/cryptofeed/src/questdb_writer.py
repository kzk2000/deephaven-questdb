"""
QuestDB writer using the official py-questdb-client SDK

One writer for trades, orderbooks, bbo and derived rows, using the official QuestDB Python client
(pinned in constraints.txt; QWP needs QuestDB >= 10). Rows are sent one tick at a time; numpy
arrays go out natively as DOUBLE[][].

Protocols (``protocol`` argument or the QUESTDB_PROTOCOL environment variable):
    ws / wss   QWP over WebSocket (default). row() only appends to a buffer and a background
               sender publishes it every ``auto_flush_interval_ms`` (default 25; compose and
               feeds.yaml set 50), so calls never block the asyncio event loop and rows are
               visible ~20-150 ms after the tick. ILP/HTTP with its defaults: ~560 ms median.
    http       ILP over HTTP. The SDK buffers for 1 s by default; flushing per tick instead
               blocks the calling thread on an HTTP round trip (and for seconds on an outage).
    tcp        ILP over TCP.

Usage:
    writer = QuestDBWriter(host='localhost')
    writer.write_trade(trade_data)
    writer.write_orderbook(book, timestamp)     # cryptofeed book -> 2D numpy arrays
    writer.write_bbo(...)                       # top of book (bbo table)
    writer.execute_sql("SELECT * FROM trades")  # REST API
"""

import asyncio
import collections
import itertools
import json
import os
import time
import urllib.parse
import urllib.request

import numpy as np
import questdb
from questdb import Sender, ServerTimestamp, TimestampNanos


def _rejection_handler(counter):
    """Build a QWP error handler that holds only a counter, never the writer.

    A bound method (writer -> connection -> handler -> writer) creates a reference cycle that
    the SDK's background threads trip over when the interpreter shuts down.
    """

    def handler(error):
        counter[0] += 1
        print(f"QuestDB rejected data: {error}")

    return handler


DEFAULT_PROTOCOL = "ws"
# Short enough for near-real-time rows, long enough that a server outage of several seconds is
# buffered and replayed instead of back-pressuring row() (10 ms stalled ~2.4 s in a 5 s outage,
# 25 ms did not). The ingest sets 50 through QUESTDB_AUTO_FLUSH_MS / feeds.yaml.
DEFAULT_AUTO_FLUSH_INTERVAL_MS = 25
# Recently written trade ids kept to drop replays (see QuestDBWriter.write_trade)
SEEN_TRADES_CAPACITY = 500_000
# newest ids loaded per (exchange, symbol) at start; 20 keys x 20,000 ~ the capacity
SEEN_PER_KEY = 20_000


class QuestDBWriter:
    """
    Unified QuestDB writer using the official SDK

    - QWP (WebSocket) or ILP via the SDK for all data (trades and orderbooks)
    - Supports numpy arrays for orderbook price levels
    - REST API for SQL queries
    """

    def __init__(
        self,
        host="127.0.0.1",
        ilp_port=9000,
        protocol=None,
        verbose=True,
        http_port=9000,
        trades_table="trades",
        orderbooks_table="orderbooks",
        auto_flush_interval_ms=None,
        sender_id=None,
        bbo_table="bbo",
        server_timestamps=None,
    ):
        """
        Initialize QuestDB writer with official SDK

        Args:
            host: QuestDB hostname (default: '127.0.0.1')
            ilp_port: ingest port - 9000 for ws/http (default), 9009 for tcp
            protocol: 'ws' (QWP, default), 'wss', 'http' or 'tcp'. Defaults to the
                QUESTDB_PROTOCOL environment variable, then 'ws'
            auto_flush_interval_ms: how long a row may sit in the client buffer (ws only).
                Every flush is one WAL commit, so a larger value means fewer, bigger commits
                and less QuestDB CPU at the price of freshness. Defaults to the
                QUESTDB_AUTO_FLUSH_MS environment variable, then 25 (compose sets 50)
            verbose: Print initialization messages (default: True)
            http_port: HTTP port for SQL queries via REST (default: 9000)
            trades_table: Destination table for trades (default: 'trades')
            orderbooks_table: Destination table for orderbooks (default: 'orderbooks')
            bbo_table: Destination table for 1-level top-of-book rows (default: 'bbo')
            server_timestamps: let QuestDB assign the designated timestamp of orderbooks and bbo
                rows when they arrive (QWP ``at=ServerTimestamp``; the client's receipt time is
                kept in ``receipt_timestamp``). Several writers then append in (nearly) time
                order instead of each committing its own, interleaved client clock, which
                avoids an out-of-order merge per commit. Defaults to the QUESTDB_SERVER_TS
                environment variable, then True. Not used for trades: their DEDUP keys include
                the timestamp.
        """
        protocol = protocol or os.environ.get("QUESTDB_PROTOCOL") or DEFAULT_PROTOCOL
        if auto_flush_interval_ms is None:
            auto_flush_interval_ms = float(
                os.environ.get("QUESTDB_AUTO_FLUSH_MS") or DEFAULT_AUTO_FLUSH_INTERVAL_MS
            )
        self.host = host
        self.ilp_port = ilp_port
        self.protocol = protocol
        self.verbose = verbose
        self.trades_table = trades_table
        self.orderbooks_table = orderbooks_table
        self.bbo_table = bbo_table
        if server_timestamps is None:
            server_timestamps = os.environ.get("QUESTDB_SERVER_TS", "1").lower() not in (
                "0",
                "false",
                "no",
                "off",
                "",
            )
        self.server_timestamps = bool(server_timestamps)
        # unique suffix for trades that arrive without an id (see write_trade)
        self._synthetic_ids = itertools.count(1)
        # (exchange, symbol, trade_id) of recent trades: a replay gets a fresh receipt
        # timestamp, so the table's DEDUP (which keys on timestamp) cannot catch it
        self._seen_trades = collections.OrderedDict()
        self._seen_capacity = int(os.environ.get("QUESTDB_SEEN_TRADES", SEEN_TRADES_CAPACITY))
        self.replays_skipped = 0
        # rows/frames the server rejected (QWP reports these asynchronously)
        self._rejections = [0]
        self._error_handler = _rejection_handler(self._rejections)

        # The SDK checks auto_flush_interval only when the next row is appended, so the last
        # row of a quiet feed would wait for the next one (seconds). A flush is therefore also
        # armed on the event loop whenever a row is written (see _arm_flush).
        self._flush_interval_s = float(auto_flush_interval_ms) / 1000.0
        self._flush_armed = False

        # Build configuration string for the SDK
        self.conf = f"{protocol}::addr={host}:{ilp_port};"
        if protocol in ("ws", "wss"):
            self.conf += f"auto_flush_interval={int(auto_flush_interval_ms)};"
        # QuestDB with access control (multi-tenant mode): this service's bearer token
        self._token = os.environ.get("QUESTDB_TOKEN") or None
        if self._token and protocol in ("ws", "wss", "http", "https"):
            self.conf += f"token={self._token};"
        # Store-and-forward (QWP only): unacknowledged rows are spooled to disk and replayed after a
        # QuestDB outage or a restart of this process. sender_id must be stable per process.
        spool = os.environ.get("QUESTDB_SF_DIR")
        if spool and protocol in ("ws", "wss"):
            sid = sender_id or os.environ.get("QUESTDB_SENDER_ID") or "writer"
            os.makedirs(spool, exist_ok=True)
            self.conf += f"sf_dir={spool};sender_id={sid};"

        # HTTP port for SQL queries (REST API)
        self.http_port = http_port
        self.base_url = f"http://{host}:{self.http_port}/exec"

        # Create sender and enter context (for persistent connection)
        self._db = None
        if protocol in ("ws", "wss"):
            # QWP: a pooled connection handle that owns a background sender
            self._db = questdb.connect(self.conf, error_handler=self._error_handler)
            self._sender = self._db.sender()
        else:
            self._sender = Sender.from_conf(self.conf)
        self._sender.__enter__()

        if verbose:
            print("QuestDB Writer (SDK) initialized:")
            print(f"  ILP:  {protocol.upper()} {host}:{ilp_port}")
            print(f"  REST: HTTP {host}:{self.http_port} (queries)")

    @property
    def rejections(self):
        """Number of server-side rejections seen so far (QWP reports them asynchronously,
        not as exceptions from row())."""
        return self._rejections[0]

    def _arm_flush(self):
        """Publish buffered rows within the flush interval even if no further row arrives.

        Called from the feed callbacks, i.e. on the event loop thread, so the SDK sender is
        only ever touched from one thread. Outside a running loop (sync callers, tests) it is
        a no-op and the SDK's own triggers apply.
        """
        if self._flush_armed or self.protocol not in ("ws", "wss"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._flush_armed = True
        loop.call_later(self._flush_interval_s, self._timed_flush)

    def _timed_flush(self):
        self._flush_armed = False
        try:
            if self._sender is not None:
                self._sender.flush()
        except Exception as e:  # never let a flush error escape into the loop
            print(f"Error flushing QuestDB writer: {e}")

    # =========================================================================
    # Row writers (for both trades and orderbooks)
    # =========================================================================

    def write_trade_fields(
        self, exchange, symbol, side, price, size, trade_id, timestamp, receipt_timestamp
    ):
        """Hot path for plain spot/perp trades (no dict, no contract extras). price/size: floats;
        timestamp/receipt_timestamp: epoch seconds (exchange time may be None). False = skipped."""
        if trade_id is None or trade_id == "":
            trade_id = f"rx-{time.time_ns()}-{next(self._synthetic_ids)}"
        else:
            trade_id = str(trade_id)
            key = (exchange, symbol, trade_id)
            seen = self._seen_trades
            if key in seen:
                self.replays_skipped += 1
                return False
            seen[key] = None
            if len(seen) > self._seen_capacity:
                seen.popitem(last=False)
        columns = {
            "price": price,
            "size": size,
            "trade_id": trade_id,
            "size_native": size,
            "contract_size": 1.0,
            "notional_usd": price * size,
        }
        if timestamp:
            columns["exchange_timestamp"] = TimestampNanos(int(timestamp * 1_000_000_000))
        self._sender.row(
            self.trades_table,
            symbols={
                "exchange": exchange,
                "symbol": symbol,
                "side": side,
                "size_unit": "BASE",
                "contract_type": "spot",
            },
            columns=columns,
            at=TimestampNanos(int((receipt_timestamp or timestamp or time.time()) * 1_000_000_000)),
        )
        self._arm_flush()
        return True

    def write_quote(
        self,
        exchange,
        symbol,
        bid_price,
        bid_size,
        ask_price,
        ask_size,
        timestamp,
        receipt_timestamp,
    ):
        """Spot top of book (the ingest `quotes` channel) into the bbo table: same as write_bbo.
        Sizes may be None (a ticker without sizes)."""
        self.write_bbo(
            exchange, symbol, bid_price, bid_size, ask_price, ask_size, timestamp, receipt_timestamp
        )

    def write_trade(self, data):
        """
        Write trade data to QuestDB via the SDK sender (QWP by default)

        Args:
            data: Trade data dict with keys: exchange, symbol, side, price, size, timestamp, etc.
        """
        try:
            # Extract data
            exchange = data["exchange"]
            symbol = data["symbol"]
            side = data["side"]
            price = data["price"]
            size = data["amount"]
            trade_id = data.get("id")
            if trade_id is None or trade_id == "":
                # trades is deduplicated on (timestamp, exchange, symbol, trade_id) and a NULL id
                # would collapse distinct trades that share a timestamp. Use a unique id: not
                # idempotent on replay, but nothing is lost.
                trade_id = f"rx-{time.time_ns()}-{next(self._synthetic_ids)}"
            else:
                trade_id = str(trade_id)
            timestamp = data.get("timestamp")
            receipt_timestamp = data.get("receipt_timestamp") or timestamp
            if not receipt_timestamp:
                receipt_timestamp = time.time()

            # Replays: the exchange re-sends its last trade on (re)subscribe and the client may
            # redeliver after a reconnect. The designated timestamp is the receipt time, so
            # a replayed trade is a new row to the table's DEDUP; recognise it here instead.
            if not trade_id.startswith("rx-"):
                key = (exchange, symbol, trade_id)
                if key in self._seen_trades:
                    self.replays_skipped += 1
                    return
                self._seen_trades[key] = None
                if len(self._seen_trades) > self._seen_capacity:
                    self._seen_trades.popitem(last=False)

            # The designated timestamp is when we received the trade: rows then commit in
            # (nearly) timestamp order, so a reader can publish a prefix of the table
            # almost immediately. The exchange's own time is kept as exchange_timestamp.
            ts_nanos = TimestampNanos(int(receipt_timestamp * 1_000_000_000))

            symbols = {
                "exchange": exchange,
                "symbol": symbol,
                "side": side,
            }
            columns = {
                "price": price,
                "size": size,
                "trade_id": trade_id,
            }
            if timestamp:
                columns["exchange_timestamp"] = TimestampNanos(int(timestamp * 1_000_000_000))
            # Contract columns. Derivative feeds pass their own (see perps.py: `size` is already
            # base coin and size_native / contract_size / notional_usd describe the venue's
            # number). Spot rows get the identity values so notional and volume queries work
            # across every row without special cases.
            size_native = data.get("size_native")
            columns["size_native"] = float(size if size_native is None else size_native)
            columns["contract_size"] = float(data.get("contract_size") or 1.0)
            notional = data.get("notional_usd")
            columns["notional_usd"] = float(price * size if notional is None else notional)
            symbols["size_unit"] = data.get("size_unit") or "BASE"
            symbols["contract_type"] = data.get("contract_type") or "spot"

            # Send via SDK (sender always exists from __init__)
            self._sender.row(
                self.trades_table,
                symbols=symbols,
                columns=columns,
                at=ts_nanos,
            )
            self._arm_flush()

        except Exception as e:
            print(f"Error writing trade to QuestDB: {e}")

    # =========================================================================
    # Orderbook Method (using SDK with 2D numpy arrays)
    # =========================================================================

    def _book_timestamp(self, receipt):
        """`at` for an orderbooks / bbo row: the server's arrival time, or the receipt time."""
        if self.server_timestamps:
            return ServerTimestamp
        return TimestampNanos(int(receipt * 1_000_000_000))

    def write_bbo(
        self,
        exchange,
        symbol,
        bid_price,
        bid_size,
        ask_price,
        ask_size,
        timestamp,
        receipt_timestamp,
    ):
        """One 1-level top-of-book row into the bbo table (spot `quotes` channel and venues whose
        full book updates rarely, e.g. Hyperliquid). Designated timestamp: server-assigned unless
        server_timestamps is off; the receipt time goes to receipt_timestamp. Sizes in base coin,
        None = NULL; timestamps are epoch seconds."""
        receipt = receipt_timestamp or timestamp or time.time()
        columns = {
            "bid": float(bid_price),
            "ask": float(ask_price),
            "receipt_timestamp": TimestampNanos(int(receipt * 1_000_000_000)),
        }
        if bid_size is not None:
            columns["bid_size"] = float(bid_size)
        if ask_size is not None:
            columns["ask_size"] = float(ask_size)
        if timestamp:
            columns["exchange_timestamp"] = TimestampNanos(int(timestamp * 1_000_000_000))
        self._sender.row(
            self.bbo_table,
            symbols={"exchange": exchange, "symbol": symbol},
            columns=columns,
            at=self._book_timestamp(receipt),
        )
        self._arm_flush()

    def write_orderbook(self, book, receipt_timestamp, depth=20, size_fn=None, symbol=None):
        """
        Write orderbook snapshot to QuestDB using SDK with 2D numpy arrays

        Sends data as DOUBLE[][] arrays using the official QuestDB Python SDK:
        - bids: 2D array [[prices...], [volumes...]]
        - asks: 2D array [[prices...], [volumes...]]

        This maps to the DOUBLE[][] columns of the orderbooks table.

        Args:
            book: Order book object from cryptofeed with book.book.bids and book.book.asks
            receipt_timestamp: Receipt timestamp in seconds (float)
            depth: Number of price levels to capture (default 20)
            size_fn: optional callable(prices, sizes) -> sizes applied to both sides, used to
                convert contract / USD sizes to base coin (see perps.SizeSpec.to_base_array)
            symbol: store the book under this symbol instead of book.symbol (venue aliases)

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # Extract data
            exchange = book.exchange
            symbol = symbol or book.symbol
            exchange_timestamp = book.timestamp

            # Designated timestamp: assigned by QuestDB on arrival (see __init__), so commits
            # from several writers stay in time order. The client's receipt time is kept as
            # receipt_timestamp and the exchange's own time, when it gives one, as
            # exchange_timestamp.
            receipt = receipt_timestamp or exchange_timestamp or time.time()
            ts_nanos = self._book_timestamp(receipt)

            # Determine depth
            max_bids = len(book.book.bids)
            max_asks = len(book.book.asks)
            bid_depth = min(depth, max_bids) if depth else max_bids
            ask_depth = min(depth, max_asks) if depth else max_asks

            # Extract top N levels
            # Note: book.bids and book.asks can be either:
            # - SortedDict from order_book library (cryptofeed live data)
            # - Regular dict/OrderedDict (tests)
            bid_prices = []
            bid_volumes = []

            if hasattr(book.book.bids, "index"):
                # SortedDict from cryptofeed
                for i in range(bid_depth):
                    price, volume = book.book.bids.index(i)
                    bid_prices.append(float(price))
                    bid_volumes.append(float(volume))
            else:
                # Regular dict - sort descending
                items = sorted(book.book.bids.items(), key=lambda x: x[0], reverse=True)[:bid_depth]
                bid_prices = [float(p) for p, _ in items]
                bid_volumes = [float(v) for _, v in items]

            ask_prices = []
            ask_volumes = []

            if hasattr(book.book.asks, "index"):
                # SortedDict from cryptofeed
                for i in range(ask_depth):
                    price, volume = book.book.asks.index(i)
                    ask_prices.append(float(price))
                    ask_volumes.append(float(volume))
            else:
                # Regular dict - sort ascending
                items = sorted(book.book.asks.items(), key=lambda x: x[0])[:ask_depth]
                ask_prices = [float(p) for p, _ in items]
                ask_volumes = [float(v) for _, v in items]

            # Create 2D numpy arrays: [[prices...], [volumes...]]
            # n-dimensional arrays create DOUBLE[][] columns in QuestDB
            if size_fn is not None:
                bid_volumes = size_fn(np.array(bid_prices), np.array(bid_volumes))
                ask_volumes = size_fn(np.array(ask_prices), np.array(ask_volumes))
            bids_2d = np.array([bid_prices, bid_volumes], dtype=np.float64)
            asks_2d = np.array([ask_prices, ask_volumes], dtype=np.float64)

            # Send via SDK (sender always exists from __init__)
            columns = {
                "bids": bids_2d,
                "asks": asks_2d,
                "receipt_timestamp": TimestampNanos(int(receipt * 1_000_000_000)),
            }
            if exchange_timestamp:
                columns["exchange_timestamp"] = TimestampNanos(
                    int(exchange_timestamp * 1_000_000_000)
                )
            self._sender.row(
                self.orderbooks_table,
                symbols={"exchange": exchange, "symbol": symbol},
                columns=columns,
                at=ts_nanos,
            )
            self._arm_flush()

            return True

        except Exception as e:
            print(f"Error writing orderbook: {e}")
            import traceback

            traceback.print_exc()
            return False

    def seed_seen_trades(self, hours=6, limit=None, exchanges=None, per_key=SEEN_PER_KEY):
        """Load the ids of recent trades from QuestDB so replays after a restart are dropped.

        Coinbase re-sends its last match on every subscribe, which can be hours old on a quiet
        symbol. Best effort: a failure only means a replay may be stored twice.

        Only `exchanges` (this process's venues) are loaded, and at most the newest `per_key`
        ids of each (exchange, symbol) within `hours`, so a busy symbol cannot crowd quiet ones
        out of the `limit` (default: the in-memory capacity, QUESTDB_SEEN_TRADES). Where a
        bound truncates the window it is logged with the effective window; the guard then
        covers that window rather than `hours`.
        """
        try:
            limit = int(limit or self._seen_capacity)
            only = ""
            if exchanges:
                only = (
                    " AND exchange IN ("
                    + ",".join("'" + e.replace("'", "''") + "'" for e in exchanges)
                    + ")"
                )
            # the newest ids (replays are of recent trades), only this process's venues
            result = self.execute_sql(
                "SELECT exchange, symbol, trade_id, cast(timestamp AS LONG) FROM ("
                "SELECT exchange, symbol, trade_id, timestamp, row_number() OVER "
                "(PARTITION BY exchange, symbol ORDER BY timestamp DESC) AS rn FROM trades "
                f"WHERE timestamp > dateadd('h', -{int(hours)}, now()){only}) "
                f"WHERE rn <= {int(per_key)} ORDER BY timestamp DESC LIMIT {limit}"
            )
            rows = (result or {}).get("dataset") or []
            for row in reversed(rows):  # oldest first: eviction drops the oldest
                self._seen_trades[(row[0], row[1], str(row[2]))] = None
            self._report_seed_window(rows, hours, limit, per_key, time.time_ns())
            return len(rows)
        except Exception as e:
            print(f"Could not seed recent trade ids: {e}")
            return 0

    @staticmethod
    def _report_seed_window(rows, hours, limit, per_key, now_ns):
        """Log where seeding was truncated and the window the replay guard then covers."""
        if not rows or len(rows[0]) < 4:
            return
        oldest = {}  # (exchange, symbol) -> [count, oldest timestamp ns]
        for ex, sym, _id, ts in rows:
            entry = oldest.setdefault((ex, sym), [0, ts])
            entry[0] += 1
            entry[1] = min(entry[1], ts)
        if len(rows) >= limit:
            # the global cap cut the newest-first list: the oldest row bounds every key
            window = (now_ns - min(v[1] for v in oldest.values())) / 3.6e12
            print(
                f"WARNING: replay guard seeded {len(rows)} ids, the cap (QUESTDB_SEEN_TRADES / "
                f"limit={limit}) truncated it: it covers the last {window:.2f} h, not {hours} h",
                flush=True,
            )
            return
        cut = {k: v for k, v in oldest.items() if v[0] >= per_key}
        if cut:
            window = (now_ns - max(v[1] for v in cut.values())) / 3.6e12
            print(
                f"replay guard: {len(cut)} of {len(oldest)} symbols hold more than {per_key} "
                f"trades in {hours} h; for them it covers the newest {per_key} ids (shortest "
                f"window {window:.2f} h), the other symbols the full {hours} h",
                flush=True,
            )

    # =========================================================================
    # REST API for queries
    # =========================================================================

    def execute_sql(self, sql):
        """
        Execute SQL query via QuestDB HTTP REST API

        Args:
            sql: SQL query string

        Returns:
            dict: Query result with 'dataset', 'columns', etc., or {'ddl': 'OK'} for DDL
        """
        try:
            params = urllib.parse.urlencode({"query": sql})
            full_url = f"{self.base_url}?{params}"
            headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}

            with urllib.request.urlopen(
                urllib.request.Request(full_url, headers=headers)
            ) as response:
                result_text = response.read().decode()
                if result_text.strip() == "":
                    return {"ddl": "OK"}

                result = json.loads(result_text)
                return result
        except Exception as e:
            print(f"Error executing SQL: {e}")
            return None

    # =========================================================================
    # Common Methods
    # =========================================================================

    def write_row(self, table, symbols, columns, timestamp):
        """Write one arbitrary row (used for derived tables such as perps_liquidity).

        `columns` entries that are None are skipped (stored as NULL). `timestamp` is epoch
        seconds (float). Returns True on success.
        """
        try:
            self._sender.row(
                table,
                symbols=symbols,
                # numpy scalars are not accepted by the SDK; .item() gives the Python value
                columns={
                    k: (v.item() if hasattr(v, "item") else v)
                    for k, v in columns.items()
                    if v is not None
                },
                at=TimestampNanos(int(timestamp * 1_000_000_000)),
            )
            self._arm_flush()
            return True
        except Exception as e:
            print(f"Error writing row to {table}: {e}")
            return False

    def flush(self, wait=False):
        """Publish buffered rows. wait=True (ws only) also blocks until the server has
        acknowledged them, about 10 ms per call: use it at shutdown or in tests, not per tick."""
        if self._sender:
            if self._db is not None:
                self._sender.flush(wait=wait)
            else:
                self._sender.flush()

    def close(self):
        """Flush and close the SDK connection (safe to call more than once)"""
        if self._sender:
            try:
                self.flush(wait=True)
            except Exception as e:
                print(f"Error flushing QuestDB writer on close: {e}")
            self._sender.__exit__(None, None, None)
            self._sender = None
            if self._db is not None:
                self._db.close()
                self._db = None
            if self.verbose:
                print("QuestDB SDK connection closed")
