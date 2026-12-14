"""Local channel that funnels every `trades`, `orderbooks` and `bbo` row into one QuestDB writer
process, which stamps them from one strictly increasing clock.

Why: each ingest process (spot workers, perps) has its own QWP sender flushing every
`flush_ms`, and every flush is one WAL commit per table. With N writers the orderbooks table
saw ~60 commits/s at ~3 rows each, and QuestDB's CPU is mostly that per-commit overhead. One
writer batches every producer's rows into one commit per flush.

Wire format (Unix stream socket, little endian), one frame per row:

    u32 length of the rest | u8 kind | body
    book (1): f64 receipt, f64 exchange_ts (NaN = none), u16 len(exchange), u16 len(symbol),
              u16 n_bids, u16 n_asks, exchange, symbol, bids float64[2*n_bids] (prices then
              sizes), asks float64[2*n_asks]
    bbo  (2): f64 receipt, f64 exchange_ts (NaN = none), f64 bid, f64 ask, f64 bid_size,
              f64 ask_size (NaN = none), u16 len(exchange), u16 len(symbol), exchange, symbol

    trade (3): f64 receipt, f64 exchange_ts (NaN = none), f64 price, f64 size, f64 size_native,
              f64 contract_size, f64 notional_usd (NaN = none for the last three), u16 lengths of
              exchange, symbol, side, trade_id, size_unit, contract_type, then those six strings
              (a trade the venue gave no id gets an `rx-` id from the producer, encode_trade)

    liquidity (4): f64 receipt, f64 exchange_ts (NaN = none), u16 lengths of exchange, symbol,
              contract_type, u16 n, those three strings, then n f64 values in the order of
              LIQUIDITY_COLUMNS (NaN = NULL; the LONG columns are whole numbers); one
              perps_liquidity row

Arrays travel as raw bytes: no pickling and no per-level Python work on the writer side.

A kind byte with the high bit set (FLAG_RESEND) marks a frame sent again after a lost
connection: the previous writer may already have stored it, so the writer checks it against
its resend guard (trades: the trade-id guard checks every trade anyway).

Acknowledgements (writer -> producer, same socket): u64 little endian = the cumulative number
of frames the writer has received on THIS connection and made durable against its own crash:
in its QuestDB sender's store-and-forward spool after a flush (QUESTDB_SF_DIR set, the
default), or confirmed by QuestDB (no spool). Sent at most once per flush, never per row.

Producers (BooksClient) never block: a frame is appended to a bounded in-memory backlog and
sent with a non-blocking socket from the caller's thread (the event loop). A frame leaves the
backlog only when the writer acknowledged it, not when the kernel took it: after a lost
connection (writer crash or restart) every unacknowledged frame is sent again, in order and
flagged, on the next connection. Duplicates are prevented on the writer side (see
books_writer.py: a restarted writer drains its spool to QuestDB and seeds its guards from the
tables before it accepts a producer). If the writer is down or slow the backlog grows up to
`max_bytes`, then the oldest frames are dropped and counted (`dropped`, logged; frames the
writer may already have flushed count too, so it can over-count). A producer killed hard loses
its unacknowledged frames (about one flush window), like a per-process sender loses its
unflushed buffer. Rows keep their own receipt time; the designated timestamp is the writer's.
"""

import asyncio
import collections
import errno
import itertools
import math
import os
import socket
import struct
import time

import numpy as np

try:
    from src.liquidity import LIQUIDITY_DOUBLE_COLUMNS, LIQUIDITY_LONG_COLUMNS
except ImportError:  # src/ on the path (the perps script)
    from liquidity import LIQUIDITY_DOUBLE_COLUMNS, LIQUIDITY_LONG_COLUMNS

KIND_BOOK = 1
KIND_BBO = 2
KIND_TRADE = 3
KIND_LIQUIDITY = 4
LIQUIDITY_COLUMNS = LIQUIDITY_LONG_COLUMNS + LIQUIDITY_DOUBLE_COLUMNS
_LONG_COLUMNS = frozenset(LIQUIDITY_LONG_COLUMNS)
FLAG_RESEND = 0x80  # high bit of the kind byte: sent again after a lost connection
NAN = float("nan")

_LEN = struct.Struct("<I")
_BOOK = struct.Struct("<ddHHHH")
_BBO = struct.Struct("<ddddddHH")
_TRADE = struct.Struct("<dddddddHHHHHH")
_LIQ = struct.Struct("<ddHHHH")
MAX_FRAME = 8 * 1024 * 1024
DEFAULT_SOCKET = "/tmp/qdb-books.sock"


_RX_IDS = itertools.count(1)


def _none_nan(v):
    return NAN if v is None else float(v)


def _nan_none(v):
    return None if math.isnan(v) else v


def encode_book(exchange, symbol, bids, asks, receipt, exchange_ts=None):
    """One orderbooks row. bids / asks: array-likes of shape (2, n) ([prices], [sizes])."""
    b = np.ascontiguousarray(bids, dtype="<f8")
    a = np.ascontiguousarray(asks, dtype="<f8")
    ex, sy = exchange.encode(), symbol.encode()
    body = b"".join(
        (
            bytes((KIND_BOOK,)),
            _BOOK.pack(
                float(receipt),
                _none_nan(exchange_ts),
                len(ex),
                len(sy),
                b.shape[1],
                a.shape[1],
            ),
            ex,
            sy,
            b.tobytes(),
            a.tobytes(),
        )
    )
    return _LEN.pack(len(body)) + body


def encode_bbo(exchange, symbol, bid, bid_size, ask, ask_size, exchange_ts, receipt):
    """One bbo row; sizes and the exchange time may be None."""
    ex, sy = exchange.encode(), symbol.encode()
    body = b"".join(
        (
            bytes((KIND_BBO,)),
            _BBO.pack(
                float(receipt),
                _none_nan(exchange_ts),
                float(bid),
                float(ask),
                _none_nan(bid_size),
                _none_nan(ask_size),
                len(ex),
                len(sy),
            ),
            ex,
            sy,
        )
    )
    return _LEN.pack(len(body)) + body


def encode_trade(
    exchange,
    symbol,
    side,
    price,
    size,
    trade_id,
    exchange_ts,
    receipt,
    size_native=None,
    contract_size=None,
    notional_usd=None,
    size_unit=None,
    contract_type=None,
):
    """One trades row (same arguments as QuestDBWriter.write_trade_row). A trade without a
    venue id gets its unique `rx-<receipt ns>-<pid>-<n>` id HERE, at the producer, so the frame
    (and a resend of it after a lost connection) always carries the same id and the writer's
    trade-id guard recognises the resend."""
    if trade_id is None or trade_id == "":
        trade_id = f"rx-{int(float(receipt) * 1_000_000_000)}-{os.getpid()}-{next(_RX_IDS)}"
    parts = [
        str(x or "").encode() for x in (exchange, symbol, side, trade_id, size_unit, contract_type)
    ]
    body = b"".join(
        (
            bytes((KIND_TRADE,)),
            _TRADE.pack(
                float(receipt),
                _none_nan(exchange_ts),
                float(price),
                float(size),
                _none_nan(size_native),
                _none_nan(contract_size),
                _none_nan(notional_usd),
                *(len(x) for x in parts),
            ),
            *parts,
        )
    )
    return _LEN.pack(len(body)) + body


def encode_liquidity(exchange, symbol, contract_type, columns, exchange_ts, receipt):
    """One perps_liquidity row; `columns` = the metrics dict of liquidity.compute_liquidity."""
    parts = [str(x or "").encode() for x in (exchange, symbol, contract_type)]
    vals = np.array([_none_nan(columns.get(c)) for c in LIQUIDITY_COLUMNS], dtype="<f8").tobytes()
    body = b"".join(
        (
            bytes((KIND_LIQUIDITY,)),
            _LIQ.pack(
                float(receipt),
                _none_nan(exchange_ts),
                *(len(x) for x in parts),
                len(LIQUIDITY_COLUMNS),
            ),  # fmt: skip
            *parts,
            vals,
        )
    )
    return _LEN.pack(len(body)) + body


def flag_resend(frame):
    """The same frame (length prefix included) with FLAG_RESEND set in its kind byte."""
    if frame[4] & FLAG_RESEND:
        return frame
    b = bytearray(frame)
    b[4] |= FLAG_RESEND
    return bytes(b)


def decode(body):
    """Frame body (after the length) -> ("book" | "bbo" | "trade", dict); dict["resend"] is
    True for a frame flagged as sent again after a lost connection."""
    kind, fields = _decode(body)
    fields["resend"] = bool(body[0] & FLAG_RESEND)
    return kind, fields


def _decode(body):
    kind = body[0] & ~FLAG_RESEND
    if kind == KIND_LIQUIDITY:
        receipt, ets, le, ls, lc, n = _LIQ.unpack_from(body, 1)
        if n != len(LIQUIDITY_COLUMNS):
            raise ValueError(f"liquidity frame has {n} columns, expected {len(LIQUIDITY_COLUMNS)}")
        o = 1 + _LIQ.size
        strs = []
        for k in (le, ls, lc):
            strs.append(bytes(body[o : o + k]).decode())
            o += k
        vals = np.frombuffer(body, dtype="<f8", count=n, offset=o).tolist()
        cols = {}
        for c, v in zip(LIQUIDITY_COLUMNS, vals):
            if not math.isnan(v):
                cols[c] = int(v) if c in _LONG_COLUMNS else v
        return "liquidity", {
            "exchange": strs[0],
            "symbol": strs[1],
            "contract_type": strs[2] or None,
            "columns": cols,
            "receipt": receipt,
            "exchange_ts": _nan_none(ets),
        }
    if kind == KIND_TRADE:
        receipt, ets, price, size, nat, csz, notl, *lens = _TRADE.unpack_from(body, 1)
        o = 1 + _TRADE.size
        strs = []
        for n in lens:
            strs.append(bytes(body[o : o + n]).decode())
            o += n
        ex, sy, side, tid, unit, ctype = strs
        return "trade", {
            "exchange": ex,
            "symbol": sy,
            "side": side,
            "price": price,
            "size": size,
            "trade_id": tid or None,
            "exchange_ts": _nan_none(ets),
            "receipt": receipt,
            "size_native": _nan_none(nat),
            "contract_size": _nan_none(csz),
            "notional_usd": _nan_none(notl),
            "size_unit": unit or None,
            "contract_type": ctype or None,
        }
    if kind == KIND_BOOK:
        receipt, ets, le, ls, nb, na = _BOOK.unpack_from(body, 1)
        o = 1 + _BOOK.size
        ex = bytes(body[o : o + le]).decode()
        o += le
        sy = bytes(body[o : o + ls]).decode()
        o += ls
        bids = np.frombuffer(body, dtype="<f8", count=2 * nb, offset=o).reshape(2, nb)
        o += 16 * nb
        asks = np.frombuffer(body, dtype="<f8", count=2 * na, offset=o).reshape(2, na)
        return "book", {
            "exchange": ex,
            "symbol": sy,
            "bids": bids,
            "asks": asks,
            "receipt": receipt,
            "exchange_ts": _nan_none(ets),
        }
    if kind == KIND_BBO:
        receipt, ets, bid, ask, bsz, asz, le, ls = _BBO.unpack_from(body, 1)
        o = 1 + _BBO.size
        ex = bytes(body[o : o + le]).decode()
        o += le
        sy = bytes(body[o : o + ls]).decode()
        return "bbo", {
            "exchange": ex,
            "symbol": sy,
            "bid": bid,
            "ask": ask,
            "bid_size": _nan_none(bsz),
            "ask_size": _nan_none(asz),
            "receipt": receipt,
            "exchange_ts": _nan_none(ets),
        }
    raise ValueError(f"unknown frame kind {kind}")


class FrameParser:
    """Incremental parser for the length-prefixed stream."""

    def __init__(self):
        self._buf = bytearray()

    def feed_partial(self, data):
        """(frames, error) for `data`: every complete frame, as (kind, fields), and the error
        that ended parsing (None if there was none). A frame whose body does not decode but
        whose length is sane is returned as ("bad", message) and skipped, the stream goes on;
        an impossible length breaks the framing, so it is the returned error and the frames
        before it are still returned."""
        self._buf += data
        buf, pos, out, err = self._buf, 0, [], None
        while len(buf) - pos >= 4:
            (n,) = _LEN.unpack_from(buf, pos)
            if n == 0 or n > MAX_FRAME:
                err = ValueError(f"bad frame length {n}")
                pos = len(buf)
                break
            if len(buf) - pos - 4 < n:
                break
            try:
                out.append(decode(bytes(buf[pos + 4 : pos + 4 + n])))
            except Exception as e:
                out.append(("bad", f"{type(e).__name__}: {e}"))
            pos += 4 + n
        del buf[:pos]
        return out, err

    def feed(self, data):
        """Every decoded (kind, fields) in `data`; raises ValueError on a broken stream."""
        out, err = self.feed_partial(data)
        if err:
            raise err
        return out


_ACK = struct.Struct("<Q")


class BooksClient:
    """Producer side: non-blocking, bounded, reconnecting, acknowledged. Call from the thread
    that runs the event loop (all feed callbacks do)."""

    def __init__(self, path=None, max_bytes=None, label="books-client", retry_s=0.05):
        self.path = path or os.environ.get("BOOKS_SOCKET") or DEFAULT_SOCKET
        self.max_bytes = int(
            max_bytes
            if max_bytes is not None
            else float(os.environ.get("BOOKS_BUFFER_MB", 64)) * 1e6
        )
        self.label = label
        self.retry_s = retry_s
        self._sock = None
        self._loop = None  # the loop that watches the socket for acks (None: polled in pump)
        # every frame the writer has not acknowledged: the first `_inflight` were completely
        # sent on this connection, the rest are waiting (the first of those maybe half-sent)
        self._q = collections.deque()
        self._inflight = 0
        self._off = 0  # bytes of _q[_inflight] already sent
        self._bytes = 0
        self._conn_acked = 0  # the writer's cumulative ack count on this connection
        self._absorb = 0  # acks still owed for in-flight frames dropped over the bound
        self._ackbuf = bytearray()
        self._next_connect = 0.0
        self._timer = None
        self._closed = False
        self.sent = 0  # frames completely handed to the kernel (a resend counts again)
        self.acked = 0
        self.resent = 0  # in-flight frames sent again after a lost connection
        self.dropped = 0
        self.reconnects = 0
        self._last_drop_log = 0.0
        self._drop_unlogged = 0

    @property
    def backlog(self):
        """Frames not yet acknowledged by the writer (sent or not)."""
        return len(self._q)

    # -- public ---------------------------------------------------------------------------
    def send_book(self, exchange, symbol, bids, asks, receipt, exchange_ts=None):
        self._enqueue(encode_book(exchange, symbol, bids, asks, receipt, exchange_ts))

    def send_bbo(self, exchange, symbol, bid, bid_size, ask, ask_size, exchange_ts, receipt):
        self._enqueue(
            encode_bbo(exchange, symbol, bid, bid_size, ask, ask_size, exchange_ts, receipt)
        )

    def send_trade(self, *args, **kwargs):
        self._enqueue(encode_trade(*args, **kwargs))

    def send_liquidity(self, exchange, symbol, contract_type, columns, exchange_ts, receipt):
        self._enqueue(
            encode_liquidity(exchange, symbol, contract_type, columns, exchange_ts, receipt)
        )

    def close(self, drain_s=2.0):
        """Deliver the backlog and wait for the writer's acks (blocking up to drain_s), then
        close. What is still unacknowledged then is counted as dropped."""
        deadline = time.monotonic() + drain_s
        while self._q and time.monotonic() < deadline:
            self.pump()
            self._read_acks()
            if self._q:
                time.sleep(0.005)
        self._closed = True
        if self._q:
            self._count_drop(len(self._q), force=True)
        self._disconnect()
        if self._timer:
            self._timer.cancel()

    # -- internals ------------------------------------------------------------------------
    def _enqueue(self, frame):
        if len(frame) - 4 > MAX_FRAME:  # the writer could not parse it: never send it
            self._count_drop(1, force=True)
            return
        self._q.append(frame)
        self._bytes += len(frame)
        n = 0
        while self._bytes > self.max_bytes and len(self._q) > 1:
            if self._inflight:
                # the writer has it (it only lacks the ack): release it before a row that
                # certainly has not been delivered; its ack is then ignored
                i = 0
                self._inflight -= 1
                self._absorb += 1
            else:
                i = 1 if self._off else 0  # a half-sent frame must be completed, not dropped
            old = self._q[i]
            del self._q[i]
            self._bytes -= len(old)
            n += 1
        self._count_drop(n)
        self.pump()

    def _count_drop(self, n, force=False):
        if n <= 0:
            return
        self.dropped += n
        self._drop_unlogged += n
        now = time.monotonic()
        if force or now - self._last_drop_log > 5:
            print(
                f"[{self.label}] books channel dropped {self._drop_unlogged} rows "
                f"({self.dropped} in total; backlog bound {self.max_bytes / 1e6:.0f} MB, "
                f"oversized frame or unacknowledged at close)",
                flush=True,
            )
            self._last_drop_log, self._drop_unlogged = now, 0

    def _connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
            s.connect(self.path)
            s.setblocking(False)
        except OSError:
            s.close()
            raise
        self._sock = s
        self.reconnects += 1
        try:  # acks are read by the loop; without one (sync callers) pump polls
            loop = asyncio.get_running_loop()
            loop.add_reader(s.fileno(), self._read_acks)
            self._loop = loop
        except (RuntimeError, NotImplementedError):
            self._loop = None

    def _disconnect(self):
        if self._sock is not None:
            if self._loop is not None:
                try:
                    self._loop.remove_reader(self._sock.fileno())
                except Exception:
                    pass
                self._loop = None
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        # the writer may not have flushed what it received: everything unacknowledged is sent
        # again on the next connection (whole frames: the reader discards a partial one),
        # flagged, so the writer checks whether it already stored it. A half-sent frame was
        # discarded by the reader: not flagged
        for i in range(self._inflight):
            self._q[i] = flag_resend(self._q[i])
        self.resent += self._inflight
        self._inflight = 0
        self._off = 0
        self._conn_acked = 0
        self._absorb = 0
        self._ackbuf.clear()

    def _lost(self):
        """The writer closed the connection or died."""
        self._disconnect()
        self._next_connect = time.monotonic() + 0.2
        if self._q:
            self._arm(0.2)

    def _read_acks(self):
        s = self._sock
        if s is None:
            return
        try:
            data = s.recv(4096)
        except BlockingIOError:
            return
        except OSError:
            self._lost()
            return
        if not data:
            self._lost()
            return
        self._ackbuf += data
        k = len(self._ackbuf) // _ACK.size
        if k:
            (count,) = _ACK.unpack_from(self._ackbuf, (k - 1) * _ACK.size)
            del self._ackbuf[: k * _ACK.size]
            self._on_ack(count)

    def _on_ack(self, count):
        delta = count - self._conn_acked
        if delta <= 0:
            return
        self._conn_acked = count
        absorbed = min(delta, self._absorb)
        self._absorb -= absorbed
        for _ in range(min(delta - absorbed, self._inflight)):
            self._bytes -= len(self._q.popleft())
            self._inflight -= 1
            self.acked += 1

    def pump(self):
        """Send as much of the backlog as the socket takes; arm a retry if some is left."""
        if self._closed:
            return
        if len(self._q) > self._inflight and self._sock is None:
            now = time.monotonic()
            if now < self._next_connect:
                self._arm()
                return
            try:
                self._connect()
            except OSError:
                self._next_connect = now + 0.5
                self._arm(0.5)
                return
        if self._sock is not None and self._loop is None:
            self._read_acks()  # no loop to do it
        while self._sock is not None and self._inflight < len(self._q):
            frame = self._q[self._inflight]
            try:
                n = self._sock.send(memoryview(frame)[self._off :])
            except BlockingIOError:
                self._arm()
                return
            except OSError as e:  # EPIPE / ECONNRESET: the writer is gone; keep the backlog
                if e.errno not in (errno.EPIPE, errno.ECONNRESET, errno.ENOTCONN):
                    print(f"[{self.label}] books channel send failed: {e}", flush=True)
                self._lost()
                return
            self._off += n
            if self._off >= len(frame):
                self._off = 0
                self._inflight += 1
                self.sent += 1
        if len(self._q) > self._inflight or (self._q and self._loop is None):
            self._arm()

    def _arm(self, delay=None):
        if self._timer is not None or self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timer = loop.call_later(delay or self.retry_s, self._on_timer)

    def _on_timer(self):
        self._timer = None
        self.pump()


class RoutedWriter:
    """A QuestDBWriter whose trades, orderbooks, bbo and perps_liquidity rows go through the
    books channel.

    Everything else (ingest_stats, SQL) is the wrapped writer's own.
    Drop-in for the handlers and the perps callbacks: same method names and arguments."""

    def __init__(self, writer, client):
        self._w = writer
        self.books_client = client

    def __getattr__(self, name):
        return getattr(self._w, name)

    def write_orderbook(self, book, receipt_timestamp, depth=20, size_fn=None, symbol=None):
        try:
            exchange_ts = book.timestamp
            receipt = receipt_timestamp or exchange_ts or time.time()
            bids, asks = self._w.extract_book(book, depth=depth, size_fn=size_fn)
            self.books_client.send_book(
                book.exchange, symbol or book.symbol, bids, asks, receipt, exchange_ts
            )
            return True
        except Exception as e:
            print(f"Error routing orderbook: {e}")
            return False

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
        receipt = receipt_timestamp or timestamp or time.time()
        self.books_client.send_bbo(
            exchange, symbol, bid_price, bid_size, ask_price, ask_size, timestamp, receipt
        )

    def write_quote(self, *args):
        self.write_bbo(*args)

    # Trades: no producer-side replay guard. The writer owns the only guard (seeded for every
    # exchange, see books_writer): a second, partial one here would not catch what matters (a
    # resend after a lost writer connection) and costs a dict lookup per trade. A replayed
    # frame is cheap and the writer counts it as `skipped`.
    def write_trade_fields(
        self, exchange, symbol, side, price, size, trade_id, timestamp, receipt_timestamp
    ):
        self.books_client.send_trade(
            exchange,
            symbol,
            side,
            price,
            size,
            trade_id,
            timestamp,
            receipt_timestamp or timestamp or time.time(),
        )
        return True

    def write_trade(self, data):
        try:
            self.books_client.send_trade(
                data["exchange"],
                data["symbol"],
                data["side"],
                data["price"],
                data["amount"],
                data.get("id"),
                data.get("timestamp"),
                data.get("receipt_timestamp") or data.get("timestamp") or time.time(),
                size_native=data.get("size_native"),
                contract_size=data.get("contract_size"),
                notional_usd=data.get("notional_usd"),
                size_unit=data.get("size_unit"),
                contract_type=data.get("contract_type"),
            )
            return True
        except Exception as e:
            print(f"Error routing trade: {e}")
            return False

    def write_liquidity(
        self, table, symbols, columns, exchange_timestamp=None, receipt_timestamp=None
    ):
        if table != "perps_liquidity":  # the channel carries only that table
            return self._w.write_liquidity(
                table, symbols, columns, exchange_timestamp, receipt_timestamp
            )
        try:
            self.books_client.send_liquidity(
                symbols["exchange"],
                symbols["symbol"],
                symbols.get("contract_type"),
                columns,
                exchange_timestamp,
                receipt_timestamp or exchange_timestamp or time.time(),
            )
            return True
        except Exception as e:
            print(f"Error routing liquidity row: {e}")
            return False

    def seed_seen_trades(self, *args, **kwargs):
        """The writer seeds the guard; nothing to load here."""
        return 0

    def close(self):
        self.books_client.close()
        self._w.close()


def route_books(writer, label="producer"):
    """`writer` itself, or a RoutedWriter around it when the shared books writer is on
    (BOOKS_SOCKET set by the supervisor for `books_writer: shared`)."""
    if not os.environ.get("BOOKS_SOCKET"):
        return writer
    print(f"[{label}] trades, orderbooks and bbo rows go to the shared writer", flush=True)
    return RoutedWriter(writer, BooksClient(label=label))
