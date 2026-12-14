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

try:  # run as a script (src/ on the path) or as src.questdb_writer from the ingest
    from trade_seed import report_seed_window, seed_query
except ImportError:
    from .trade_seed import report_seed_window, seed_query


def default_host():
    """QuestDB host: QUESTDB_HOST, else `questdb` inside the compose network, else localhost."""
    return os.environ.get("QUESTDB_HOST") or (
        "questdb" if os.environ.get("IS_DOCKER") else "127.0.0.1"
    )


def ns_int(seconds):
    """Epoch seconds -> integer nanoseconds, exactly as stored (books_writer's resend guard
    compares receipt times read back from QuestDB with this)."""
    return int(seconds * 1_000_000_000)


def _ns(seconds):
    """Epoch seconds -> TimestampNanos."""
    return TimestampNanos(ns_int(seconds))


def batch_too_large(exc):
    """Classify an SDK exception from row(): None (not BatchTooLarge), "row" (this row alone
    does not fit in a QWP frame; the rows buffered before it were kept or published) or
    "discarded" (the rows buffered before it did not fit either and the SDK DROPPED them, e.g.
    after the frame cap shrank on reconnect)."""
    code = getattr(exc, "code", None)
    if code is None or getattr(code, "name", str(code)).split(".")[-1] != "BatchTooLarge":
        return None
    return "discarded" if "discarded" in str(exc) else "row"


def iso_to_ns(value):
    """A timestamp from QuestDB's REST JSON ('2026-12-13T10:00:00.123456789Z', micro or nano
    digits) -> epoch nanoseconds; None for None."""
    if not value:
        return None
    import datetime

    text = str(value).rstrip("Z")
    base, _, frac = text.partition(".")
    dt = datetime.datetime.fromisoformat(base).replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp()) * 1_000_000_000 + int((frac + "000000000")[:9])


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
FALSE_VALUES = ("0", "false", "no", "off", "")
# Short enough for near-real-time rows, long enough that a server outage of several seconds is
# buffered and replayed instead of back-pressuring row() (10 ms stalled ~2.4 s in a 5 s outage,
# 25 ms did not). The ingest sets 50 through QUESTDB_AUTO_FLUSH_MS / feeds.yaml.
DEFAULT_AUTO_FLUSH_INTERVAL_MS = 25
FLUSH_MODES = ("adaptive", "interval")
DEFAULT_FLUSH_MODE = "adaptive"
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
        host=None,
        ilp_port=None,
        protocol=None,
        verbose=True,
        http_port=None,
        trades_table="trades",
        orderbooks_table="orderbooks",
        auto_flush_interval_ms=None,
        sender_id=None,
        bbo_table="bbo",
        server_timestamps=None,
        flush_mode=None,
    ):
        """
        Initialize QuestDB writer with official SDK

        Args:
            host: QuestDB hostname (default: default_host())
            ilp_port: ingest port - 9000 for ws/http (default), 9009 for tcp
            protocol: 'ws' (QWP, default), 'wss', 'http' or 'tcp'. Defaults to the
                QUESTDB_PROTOCOL environment variable, then 'ws'
            auto_flush_interval_ms: how long a row may sit in the client buffer (ws only).
                Every flush is one WAL commit, so a larger value means fewer, bigger commits
                and less QuestDB CPU at the price of freshness. Defaults to the
                QUESTDB_AUTO_FLUSH_MS environment variable, then 25 (compose sets 50)
            flush_mode: 'adaptive' (default) or 'interval' (ws only). interval: the SDK
                publishes a row once the buffer is `auto_flush_interval_ms` old (checked when
                the next row is appended) plus a timer for the last row of a quiet feed.
                adaptive: a row arriving at least one interval after the last flush is sent
                at once (next loop iteration, so rows of one tick share a frame); otherwise a
                flush is armed for last flush + interval. Under load that is the same one
                flush per interval (same WAL commits/s), after a quiet gap the first row
                skips the wait. Without a running event loop (sync callers) adaptive applies
                the SDK's interval rule itself (see _arm_flush). Defaults to the
                QUESTDB_FLUSH_MODE environment variable.
            verbose: Print initialization messages (default: True)
            http_port: HTTP port for SQL queries via REST (default: 9000)
            trades_table: Destination table for trades (default: 'trades')
            orderbooks_table: Destination table for orderbooks (default: 'orderbooks')
            bbo_table: Destination table for 1-level top-of-book rows (default: 'bbo')
            server_timestamps: opt-in: let QuestDB assign the designated timestamp of orderbooks
                and bbo rows (QWP ``at=ServerTimestamp``). Default False (env QUESTDB_SERVER_TS,
                "1" = on): this writer stamps every row of trades, orderbooks and bbo itself
                from one strictly increasing clock (``_stamp``: max(now_ns, previous + 1)), so
                a single sender appends in timestamp order, as the server stamp did, and trades
                (whose DEDUP keys include the timestamp) can use the same logic. The client's
                receipt time is kept in ``receipt_timestamp`` on all three tables. Only the
                rows of ONE process are ordered: with several writers (books_writer: per_worker)
                their clocks interleave and commits are out of order again, so the supervisor
                sets QUESTDB_SERVER_TS=1 in that mode unless it is set explicitly.
        """
        host = host or default_host()
        protocol = protocol or os.environ.get("QUESTDB_PROTOCOL") or DEFAULT_PROTOCOL
        if auto_flush_interval_ms is None:
            auto_flush_interval_ms = float(
                os.environ.get("QUESTDB_AUTO_FLUSH_MS") or DEFAULT_AUTO_FLUSH_INTERVAL_MS
            )
        flush_mode = flush_mode or os.environ.get("QUESTDB_FLUSH_MODE") or DEFAULT_FLUSH_MODE
        flush_mode = flush_mode.lower()
        if flush_mode not in FLUSH_MODES:
            raise ValueError(f"flush_mode must be one of {FLUSH_MODES}, got {flush_mode!r}")
        self.flush_mode = flush_mode
        # QUESTDB_PORT: QuestDB's REST / QWP port (default 9000), for a QuestDB on other ports
        ilp_port = int(ilp_port or os.environ.get("QUESTDB_PORT") or 9000)
        http_port = int(http_port or os.environ.get("QUESTDB_PORT") or 9000)
        self.host = host
        self.ilp_port = ilp_port
        self.protocol = protocol
        self.verbose = verbose
        self.trades_table = trades_table
        self.orderbooks_table = orderbooks_table
        self.bbo_table = bbo_table
        if server_timestamps is None:
            server_timestamps = os.environ.get("QUESTDB_SERVER_TS", "0").lower() not in FALSE_VALUES
        self.server_timestamps = bool(server_timestamps)
        self._time_ns = time.time_ns  # replaced in tests
        self._last_stamp = 0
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
        self._clock = time.monotonic  # replaced in tests
        self._last_flush = float("-inf")
        # called (no arguments) after an explicit flush: the books writer acknowledges to its
        # producers the rows that are now in the sender
        self.after_flush = None

        self._pending_since = None  # adaptive without a loop: when the buffer got its first row

        # Build configuration string for the SDK
        self.conf = f"{protocol}::addr={host}:{ilp_port};"
        if protocol in ("ws", "wss"):
            # adaptive drives the time-based flush itself: the SDK's interval would add flushes
            # (the row-count trigger, 600 rows, stays as a safety valve). Outside an event loop
            # (sync callers) _arm_flush applies the SDK's interval rule itself.
            if self.flush_mode == "adaptive":
                self.conf += "auto_flush_interval=off;"
            else:
                self.conf += f"auto_flush_interval={int(auto_flush_interval_ms)};"
        # QuestDB with access control (multi-tenant mode): this service's bearer token
        self._token = os.environ.get("QUESTDB_TOKEN") or None
        if self._token and protocol in ("ws", "wss", "http", "https"):
            self.conf += f"token={self._token};"
        # Store-and-forward (QWP only): unacknowledged rows are spooled to disk and replayed after a
        # QuestDB outage or a restart of this process. sender_id must be stable per process.
        spool = os.environ.get("QUESTDB_SF_DIR")
        # True: a flushed row is in the on-disk spool, i.e. survives a crash of this process
        self.spooled = bool(spool and protocol in ("ws", "wss"))
        # QWP frame sequence number of the newest flush (None: nothing published yet); the
        # books writer acknowledges producer frames against it when there is no spool
        self.last_fsn = None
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

    def _stamp(self):
        """The designated timestamp of the next row: max(now_ns, previous + 1), one counter for
        every table, so rows of this writer are strictly increasing in append order."""
        ns = self._time_ns()
        if ns <= self._last_stamp:
            ns = self._last_stamp + 1
        self._last_stamp = ns
        return ns

    def _arm_flush(self):
        """Publish buffered rows within the flush interval even if no further row arrives.

        Called from the feed callbacks, i.e. on the event loop thread, so the SDK sender is
        only ever touched from one thread. Outside a running loop (sync callers such as
        tests/utils/synthetic_feed.py and tests/conftest.py): in interval mode the SDK's own
        interval applies; in adaptive mode (SDK interval off) the same rule is applied here,
        i.e. the buffer is published when a row is appended and the buffer's first row is at
        least one interval old (the last rows of a burst wait for the next row or an explicit
        flush / close, as with the SDK interval).
        """
        if self._flush_armed or self.protocol not in ("ws", "wss"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if self.flush_mode == "adaptive":
                now = self._clock()
                if self._pending_since is None:
                    self._pending_since = now
                elif now - self._pending_since >= self._flush_interval_s:
                    try:
                        self.flush()
                    except Exception as e:
                        print(f"Error flushing QuestDB writer: {e}")
            return
        self._flush_armed = True
        if self.flush_mode == "adaptive":
            wait = self._last_flush + self._flush_interval_s - self._clock()
            if wait <= 0:
                # quiet for a whole interval: publish now (next iteration, so the rows of
                # this tick share one frame)
                loop.call_soon(self._timed_flush)
                return
            loop.call_later(wait, self._timed_flush)
            return
        loop.call_later(self._flush_interval_s, self._timed_flush)

    def _timed_flush(self):
        self._flush_armed = False
        try:
            if self._sender is not None:
                self._last_flush = self._clock()
                self._publish()
                if self.after_flush is not None:
                    self.after_flush()
        except Exception as e:  # never let a flush error escape into the loop
            print(f"Error flushing QuestDB writer: {e}")

    def _publish(self, wait=False):
        """Publish the buffer; on QWP also record the newest published frame sequence number
        (last_fsn: it covers this flush and whatever the SDK auto-flushed before it)."""
        self._pending_since = None
        if self._db is None:
            self._sender.flush()
            return
        self._sender.flush(wait=wait)
        fsn = self._sender.published_fsn()
        if fsn is not None:
            self.last_fsn = fsn

    def buffered_rows(self):
        """Rows in the SDK buffer (not yet published), None if the sender cannot tell."""
        try:
            return len(self._sender)
        except Exception:
            return None

    def forget_trade(self, key):
        """Drop (exchange, symbol, trade_id) from the replay guard: its row never reached the
        spool or QuestDB (a discarded SDK buffer), so a resend of it must be written."""
        self._seen_trades.pop(key, None)

    def seed_stamp(self, tables):
        """Start the stamp clock above the newest designated timestamp already stored in
        `tables` (a host clock behind the previous writer's newest stamp would otherwise put
        new rows below max(timestamp): late rows for readers, O3 commits). Returns that newest
        stamp in ns (None if nothing was read). Best effort."""
        newest = None
        for t in tables:
            try:
                res = self.execute_sql(f"SELECT max(timestamp) FROM {t}") or {}
                ns = iso_to_ns((res.get("dataset") or [[None]])[0][0])
            except Exception as e:
                print(f"Could not read max(timestamp) of {t}: {e}")
                continue
            if ns is not None and (newest is None or ns > newest):
                newest = ns
        if newest is not None and newest > self._last_stamp:
            self._last_stamp = newest  # _stamp() gives at least newest + 1
        return newest

    def acked_fsn(self):
        """Highest frame sequence number QuestDB has confirmed (committed to its WAL, or
        rejected and dropped), None before the first one. QWP only."""
        return self._sender.acked_fsn() if self._db is not None else None

    def wait_confirmed(self, timeout=None, poll_s=0.02, log_every_s=10.0, label="writer"):
        """Block until QuestDB has confirmed every frame published so far, including what
        store-and-forward recovered from the spool of a previous run of this sender (replayed
        in the background after the sender opened). Returns True when confirmed, False when
        `timeout` (seconds, None = no limit) passed first. QWP only (else True at once)."""
        if self._db is None:
            return True
        start = time.monotonic()
        next_log = start + log_every_s
        while True:
            pub, acked = self._sender.published_fsn(), self._sender.acked_fsn()
            if pub is None or (acked is not None and acked >= pub):
                return True
            now = time.monotonic()
            if timeout is not None and now - start >= timeout:
                return False
            if now >= next_log:
                print(
                    f"[{label}] waiting for QuestDB to confirm the spool: frame {acked} of {pub}",
                    flush=True,
                )
                next_log = now + log_every_s
            time.sleep(poll_s)

    # =========================================================================
    # Row writers (for both trades and orderbooks)
    # =========================================================================

    def _claim_trade_id(self, exchange, symbol, trade_id):
        """The id to store for a trade, or None for a replay (counted in replays_skipped); the
        id is marked seen at once. Writers that can fail after the claim use `_peek_trade_id`
        and `_mark_seen` instead (the id is only remembered once the row is in the sender)."""
        tid, key = self._peek_trade_id(exchange, symbol, trade_id)
        if tid is not None:
            self._mark_seen(key)
        return tid

    def _peek_trade_id(self, exchange, symbol, trade_id):
        """(id to store, seen-key) or (None, None) for a replay (counted in replays_skipped).

        trades is deduplicated on (timestamp, exchange, symbol, trade_id) and a NULL id would
        collapse distinct trades that share a timestamp, so a trade without an id gets a unique
        `rx-` one (key None: not idempotent on replay, but nothing is lost). Otherwise: the
        exchange re-sends its last trade on (re)subscribe and a producer may redeliver after a
        lost connection; every row gets a fresh designated timestamp, so a replay would be a
        new row to the table's DEDUP and is recognised here by (exchange, symbol, id)."""
        if trade_id is None or trade_id == "":
            # the shared writer's producers assign this id themselves (books_channel.encode_trade),
            # so a resend of such a trade carries the same id and is recognised
            return f"rx-{self._time_ns()}-{next(self._synthetic_ids)}", None
        trade_id = str(trade_id)
        key = (exchange, symbol, trade_id)
        if key in self._seen_trades:
            self.replays_skipped += 1
            return None, None
        return trade_id, key

    def _mark_seen(self, key):
        if key is None:
            return
        seen = self._seen_trades
        seen[key] = None
        if len(seen) > self._seen_capacity:
            seen.popitem(last=False)

    def write_trade_row(
        self,
        exchange,
        symbol,
        side,
        price,
        size,
        trade_id,
        timestamp,
        receipt_timestamp,
        size_native=None,
        contract_size=None,
        notional_usd=None,
        size_unit=None,
        contract_type=None,
    ):
        """The one trade row writer. price/size/...: floats; timestamp (exchange time, may be
        None) and receipt_timestamp: epoch seconds. Defaults give a plain spot trade. Returns
        False for a replay (dropped). Raises when the sender rejects the row; the id is then NOT
        remembered (it was only claimed, not stored)."""
        trade_id, key = self._peek_trade_id(exchange, symbol, trade_id)
        if trade_id is None:
            return False
        receipt = receipt_timestamp or timestamp or time.time()
        columns = {
            "price": price,
            "size": size,
            "trade_id": trade_id,
            "size_native": float(size if size_native is None else size_native),
            "contract_size": float(contract_size or 1.0),
            "notional_usd": float(price * size if notional_usd is None else notional_usd),
            "receipt_timestamp": _ns(receipt),
        }
        if timestamp:
            columns["exchange_timestamp"] = _ns(timestamp)
        self._sender.row(
            self.trades_table,
            symbols={
                "exchange": exchange,
                "symbol": symbol,
                "side": side,
                "size_unit": size_unit or "BASE",
                "contract_type": contract_type or "spot",
            },
            columns=columns,
            at=TimestampNanos(self._stamp()),
        )
        self._mark_seen(key)
        self._arm_flush()
        return True

    def write_trade_fields(
        self, exchange, symbol, side, price, size, trade_id, timestamp, receipt_timestamp
    ):
        """Hot path for plain spot/perp trades (no dict, no contract extras). price/size: floats;
        timestamp/receipt_timestamp: epoch seconds (exchange time may be None). False = skipped."""
        return self.write_trade_row(
            exchange, symbol, side, price, size, trade_id, timestamp, receipt_timestamp
        )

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
            data: Trade data dict with keys: exchange, symbol, side, price, amount, id,
                timestamp, receipt_timestamp and optionally the contract columns (perps.py:
                `amount` is already base coin and size_native / contract_size / notional_usd /
                size_unit / contract_type describe the venue's number).
        """
        try:
            return self.write_trade_row(
                data["exchange"],
                data["symbol"],
                data["side"],
                data["price"],
                data["amount"],
                data.get("id"),
                data.get("timestamp"),
                data.get("receipt_timestamp") or data.get("timestamp"),
                size_native=data.get("size_native"),
                contract_size=data.get("contract_size"),
                notional_usd=data.get("notional_usd"),
                size_unit=data.get("size_unit"),
                contract_type=data.get("contract_type"),
            )
        except Exception as e:
            print(f"Error writing trade to QuestDB: {e}")
            return False

    # =========================================================================
    # Orderbook Method (using SDK with 2D numpy arrays)
    # =========================================================================

    def _book_timestamp(self, receipt):
        """`at` for an orderbooks / bbo row: this writer's strictly increasing stamp, or (opt-in)
        the server's arrival time."""
        if self.server_timestamps:
            return ServerTimestamp
        return TimestampNanos(self._stamp())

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
            "receipt_timestamp": _ns(receipt),
        }
        if bid_size is not None:
            columns["bid_size"] = float(bid_size)
        if ask_size is not None:
            columns["ask_size"] = float(ask_size)
        if timestamp:
            columns["exchange_timestamp"] = _ns(timestamp)
        self._sender.row(
            self.bbo_table,
            symbols={"exchange": exchange, "symbol": symbol},
            columns=columns,
            at=self._book_timestamp(receipt),
        )
        self._arm_flush()

    @staticmethod
    def _top_levels(side, depth, reverse):
        """(prices, sizes) lists of the best `depth` levels (0 = all) of one book side: a
        SortedDict from cryptofeed's order_book (live data) or a plain dict (tests)."""
        n = min(depth, len(side)) if depth else len(side)
        if hasattr(side, "index"):
            levels = [side.index(i) for i in range(n)]
        else:
            levels = sorted(side.items(), key=lambda x: x[0], reverse=reverse)[:n]
        return [float(p) for p, _ in levels], [float(v) for _, v in levels]

    @staticmethod
    def extract_book(book, depth=20, size_fn=None):
        """Top `depth` levels of a cryptofeed book as two (2, n) float64 arrays
        ([prices], [sizes]) for bids and asks. `size_fn(prices, sizes)` converts contract / USD
        sizes to base coin (see perps.SizeSpec.to_base_array)."""
        bid_prices, bid_volumes = QuestDBWriter._top_levels(book.book.bids, depth, True)
        ask_prices, ask_volumes = QuestDBWriter._top_levels(book.book.asks, depth, False)
        if size_fn is not None:
            bid_volumes = size_fn(np.array(bid_prices), np.array(bid_volumes))
            ask_volumes = size_fn(np.array(ask_prices), np.array(ask_volumes))
        # n-dimensional arrays create DOUBLE[][] columns in QuestDB
        return (
            np.array([bid_prices, bid_volumes], dtype=np.float64),
            np.array([ask_prices, ask_volumes], dtype=np.float64),
        )

    def write_orderbook_arrays(
        self, exchange, symbol, bids_2d, asks_2d, receipt, exchange_timestamp=None
    ):
        """One orderbooks row from two (2, n) arrays ([prices], [sizes]). Designated timestamp:
        assigned by QuestDB on arrival (see __init__) so commits from several writers stay in
        time order; the receipt time is kept as receipt_timestamp and the exchange's own time,
        when it gives one, as exchange_timestamp."""
        columns = {
            "bids": bids_2d,
            "asks": asks_2d,
            "receipt_timestamp": _ns(receipt),
        }
        if exchange_timestamp:
            columns["exchange_timestamp"] = _ns(exchange_timestamp)
        self._sender.row(
            self.orderbooks_table,
            symbols={"exchange": exchange, "symbol": symbol},
            columns=columns,
            at=self._book_timestamp(receipt),
        )
        self._arm_flush()
        return True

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
            exchange_timestamp = book.timestamp
            receipt = receipt_timestamp or exchange_timestamp or time.time()
            bids_2d, asks_2d = self.extract_book(book, depth=depth, size_fn=size_fn)
            return self.write_orderbook_arrays(
                book.exchange, symbol or book.symbol, bids_2d, asks_2d, receipt, exchange_timestamp
            )
        except Exception as e:
            print(f"Error writing orderbook: {e}")
            import traceback

            traceback.print_exc()
            return False

    def seed_seen_trades(self, hours=6, limit=None, exchanges=None, per_key=SEEN_PER_KEY):
        """Load the ids of recent trades from QuestDB so replays after a restart are dropped
        (query and logging in trade_seed.py). Best effort: a failure only means a replay may be
        stored twice. Returns the number of ids loaded."""
        try:
            limit = int(limit or self._seen_capacity)
            result = self.execute_sql(seed_query(hours, limit, exchanges, per_key))
            rows = (result or {}).get("dataset") or []
            for row in reversed(rows):  # oldest first: eviction drops the oldest
                self._seen_trades[(row[0], row[1], str(row[2]))] = None
            report_seed_window(rows, hours, limit, per_key, time.time_ns())
            return len(rows)
        except Exception as e:
            print(f"Could not seed recent trade ids: {e}")
            return 0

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
                at=_ns(timestamp),
            )
            self._arm_flush()
            return True
        except Exception as e:
            print(f"Error writing row to {table}: {e}")
            return False

    def write_liquidity(
        self, table, symbols, columns, exchange_timestamp=None, receipt_timestamp=None
    ):
        """One perps_liquidity row: like write_row, but stamped from this writer's clock
        (`_stamp`, as trades / orderbooks / bbo) with the receipt time in receipt_timestamp and
        the venue's time in exchange_timestamp. Columns that are None are NULL. True on
        success."""
        try:
            return self.write_liquidity_row(
                table, symbols, columns, exchange_timestamp, receipt_timestamp
            )
        except Exception as e:
            print(f"Error writing row to {table}: {e}")
            return False

    def write_liquidity_row(self, table, symbols, columns, exchange_timestamp, receipt_timestamp):
        """write_liquidity without the catch (the books writer handles sender errors)."""
        cols = {
            k: (v.item() if hasattr(v, "item") else v) for k, v in columns.items() if v is not None
        }
        cols["receipt_timestamp"] = _ns(receipt_timestamp or exchange_timestamp or time.time())
        if exchange_timestamp:
            cols["exchange_timestamp"] = _ns(exchange_timestamp)
        self._sender.row(table, symbols=symbols, columns=cols, at=TimestampNanos(self._stamp()))
        self._arm_flush()
        return True

    def flush(self, wait=False):
        """Publish buffered rows. wait=True (ws only) also blocks until the server has
        acknowledged them, about 10 ms per call: use it at shutdown or in tests, not per tick."""
        if self._sender:
            self._last_flush = self._clock()
            self._publish(wait=wait)
            if self.after_flush is not None:
                self.after_flush()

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
