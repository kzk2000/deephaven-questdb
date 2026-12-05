"""Local channel that funnels every `orderbooks` and `bbo` row into one QuestDB writer process.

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

Arrays travel as raw bytes: no pickling and no per-level Python work on the writer side.

Producers (BooksClient) never block: a frame is appended to a bounded in-memory backlog and
sent with a non-blocking socket from the caller's thread (the event loop). If the writer is
down (restarting) or slow, the backlog grows up to `max_bytes`, then the oldest frames are
dropped and counted (`dropped`, logged); the client reconnects with a short backoff and
replays the backlog in order. Rows keep their own receipt time; the designated timestamp is
assigned by QuestDB on arrival as before (QUESTDB_SERVER_TS semantics are the writer's).
"""

import asyncio
import collections
import errno
import math
import os
import socket
import struct
import time

import numpy as np

KIND_BOOK = 1
KIND_BBO = 2
NAN = float("nan")

_LEN = struct.Struct("<I")
_BOOK = struct.Struct("<ddHHHH")
_BBO = struct.Struct("<ddddddHH")
MAX_FRAME = 8 * 1024 * 1024
DEFAULT_SOCKET = "/tmp/qdb-books.sock"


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


def decode(body):
    """Frame body (after the length) -> ("book", dict) or ("bbo", dict)."""
    kind = body[0]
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

    def feed(self, data):
        """Yield decoded (kind, fields) for every complete frame in `data`."""
        self._buf += data
        buf, pos, out = self._buf, 0, []
        while len(buf) - pos >= 4:
            (n,) = _LEN.unpack_from(buf, pos)
            if n == 0 or n > MAX_FRAME:
                raise ValueError(f"bad frame length {n}")
            if len(buf) - pos - 4 < n:
                break
            out.append(decode(bytes(buf[pos + 4 : pos + 4 + n])))
            pos += 4 + n
        del buf[:pos]
        return out


class BooksClient:
    """Producer side: non-blocking, bounded, reconnecting. Call from the thread that runs the
    event loop (all feed callbacks do)."""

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
        self._q = collections.deque()  # frames not completely sent
        self._off = 0  # bytes of _q[0] already sent
        self._bytes = 0
        self._next_connect = 0.0
        self._timer = None
        self._closed = False
        self.sent = 0
        self.dropped = 0
        self.reconnects = 0
        self._last_drop_log = 0.0
        self._drop_unlogged = 0

    @property
    def backlog(self):
        return len(self._q)

    # -- public ---------------------------------------------------------------------------
    def send_book(self, exchange, symbol, bids, asks, receipt, exchange_ts=None):
        self._enqueue(encode_book(exchange, symbol, bids, asks, receipt, exchange_ts))

    def send_bbo(self, exchange, symbol, bid, bid_size, ask, ask_size, exchange_ts, receipt):
        self._enqueue(
            encode_bbo(exchange, symbol, bid, bid_size, ask, ask_size, exchange_ts, receipt)
        )

    def close(self, drain_s=2.0):
        """Try to deliver the backlog (blocking up to drain_s), then close."""
        deadline = time.monotonic() + drain_s
        while self._q and time.monotonic() < deadline:
            self.pump()
            if self._q:
                time.sleep(0.01)
        self._closed = True
        if self._q:
            self._count_drop(len(self._q), force=True)
        self._disconnect()
        if self._timer:
            self._timer.cancel()

    # -- internals ------------------------------------------------------------------------
    def _enqueue(self, frame):
        self._q.append(frame)
        self._bytes += len(frame)
        n = 0
        while self._bytes > self.max_bytes and len(self._q) > 1:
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
                f"[{self.label}] books channel backlog over {self.max_bytes / 1e6:.0f} MB: "
                f"dropped {self._drop_unlogged} rows ({self.dropped} in total)",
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

    def _disconnect(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._off = 0  # the reader discards a partial frame, so resend the whole one

    def pump(self):
        """Send as much of the backlog as the socket takes; arm a retry if some is left."""
        if self._closed:
            return
        if self._q and self._sock is None:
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
        while self._q:
            frame = self._q[0]
            try:
                n = self._sock.send(memoryview(frame)[self._off :])
            except BlockingIOError:
                self._arm()
                return
            except OSError as e:  # EPIPE / ECONNRESET: the writer is gone; keep the backlog
                if e.errno not in (errno.EPIPE, errno.ECONNRESET, errno.ENOTCONN):
                    print(f"[{self.label}] books channel send failed: {e}", flush=True)
                self._disconnect()
                self._next_connect = time.monotonic() + 0.2
                self._arm(0.2)
                return
            self._off += n
            if self._off >= len(frame):
                self._q.popleft()
                self._bytes -= len(frame)
                self._off = 0
                self.sent += 1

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
    """A QuestDBWriter whose orderbooks and bbo rows go through the books channel.

    Everything else (trades, ingest_stats, liquidity rows, SQL) is the wrapped writer's own.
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

    def close(self):
        self.books_client.close()
        self._w.close()


def route_books(writer, label="producer"):
    """`writer` itself, or a RoutedWriter around it when the shared books writer is on
    (BOOKS_SOCKET set by the supervisor for `books_writer: shared`)."""
    if not os.environ.get("BOOKS_SOCKET"):
        return writer
    print(f"[{label}] orderbooks and bbo rows go to the shared writer", flush=True)
    return RoutedWriter(writer, BooksClient(label=label))
