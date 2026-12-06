"""The shared QuestDB writer for `orderbooks` and `bbo` (feeds.yaml `books_writer: shared`).

    python -m src.ingest.books_writer

Listens on a Unix socket (BOOKS_SOCKET), decodes the frames of src/ingest/books_channel.py
and appends them to ONE QWP sender (store-and-forward spool, sender id `ingest-books`), so every
producer's rows share the same flush and the same WAL commit. Reports its own rows/s,
loop lag and rejections to `ingest_stats` as worker `<host>-books`, channels `orderbooks` / `bbo`.
Started and restarted by the supervisor; producers buffer while it is down.

Delivery: each flush of the QuestDB sender is followed by one u64 acknowledgement per connection
(frames received so far on it); a producer keeps a frame until it is acknowledged and sends the
unacknowledged ones again after a lost connection (at-least-once, see books_channel.py).
Graceful stop (SIGTERM, after the supervisor stopped the producers): stop accepting, read every
connection to EOF (a producer closes its side when it exits), flush, exit; BOOKS_DRAIN_SECONDS
(default 8) bounds the wait for producers that are still connected.
"""

import asyncio
import os
import socket
import struct
import sys
import time

from src.ingest.books_channel import DEFAULT_SOCKET, FrameParser
from src.ingest.stats import Stats

_ACK = struct.Struct("<Q")


class AckHub:
    """The open connections; `ack_all` runs after every flush of the QuestDB sender."""

    def __init__(self):
        self.sinks = set()

    def ack_all(self):
        for s in list(self.sinks):
            s.ack()


class Sink(asyncio.Protocol):
    def __init__(self, writer, stats, hub=None):
        self.writer, self.stats = writer, stats
        self.hub = hub or AckHub()
        self.parser = FrameParser()
        self.books = stats.channel("orderbooks")
        self.bbo = stats.channel("bbo")
        self.transport = None
        self.applied = 0  # frames handled on this connection (the producer's numbering)
        self.acked = 0

    def connection_made(self, transport):
        self.transport = transport
        self.hub.sinks.add(self)

    def connection_lost(self, exc):
        self.hub.sinks.discard(self)
        self.transport = None

    def ack(self):
        """Tell the producer how many frames are in the sender (called after a flush)."""
        if self.applied != self.acked and self.transport is not None:
            self.transport.write(_ACK.pack(self.applied))
            self.acked = self.applied

    def data_received(self, data):
        frames, err = self.parser.feed_partial(data)
        for kind, f in frames:
            self.applied += 1
            if kind == "bad":  # undecodable body, framing intact: skip it
                print(f"[books-writer] bad frame skipped: {f}", flush=True)
                self.books.skipped += 1
                continue
            try:
                self._apply(kind, f)
            except Exception as e:  # one bad row must not stop the stream
                print(f"[books-writer] row failed: {e}", flush=True)
                (self.books if kind == "book" else self.bbo).skipped += 1
        if err is not None:
            # the frames before the broken one were applied: flush and ack them first, so the
            # producer does not send them again, then drop the connection
            print(f"[books-writer] bad stream, closing connection: {err}", flush=True)
            flush = getattr(self.writer, "flush", None)
            if flush is not None:
                try:
                    flush()
                except Exception as e:
                    print(f"[books-writer] flush failed: {e}", flush=True)
            self.ack()
            if self.transport is not None:
                self.transport.close()

    def _apply(self, kind, f):
        w = self.writer
        st = self.books if kind == "book" else self.bbo
        st.msgs += 1
        if f["exchange_ts"]:
            st.delay(f["receipt"] - f["exchange_ts"])
        if kind == "book":
            ok = w.write_orderbook_arrays(
                f["exchange"], f["symbol"], f["bids"], f["asks"], f["receipt"], f["exchange_ts"]
            )
        else:
            ok = w.write_bbo(
                f["exchange"], f["symbol"], f["bid"], f["bid_size"], f["ask"], f["ask_size"],
                f["exchange_ts"], f["receipt"],
            )  # fmt: skip
        if ok is False:
            st.skipped += 1
        else:
            st.rows += 1


async def amain(path):
    from src.questdb_writer import QuestDBWriter

    name = f"{os.environ.get('INGEST_NAME') or socket.gethostname()}-books"
    writer = QuestDBWriter(sender_id="ingest-books")
    hub = AckHub()
    writer.after_flush = hub.ack_all  # rows are in the sender: acknowledge them
    stats = Stats(name, "all", 0, writer, interval=float(os.environ.get("STATS_SECONDS", 10)))
    loop = asyncio.get_running_loop()
    tmp = f"{path}.{os.getpid()}"
    if os.path.exists(tmp):
        os.unlink(tmp)
    # bind a private name, then rename over the public one: producers never see a missing or
    # half-created socket, and a stale file from a killed predecessor is replaced
    server = await loop.create_unix_server(lambda: Sink(writer, stats, hub), path=tmp, backlog=128)
    os.replace(tmp, path)
    print(f"[{name}] listening on {path}", flush=True)
    stop = asyncio.Event()
    for sig in ("SIGTERM", "SIGINT"):
        import signal

        loop.add_signal_handler(getattr(signal, sig), stop.set)
    bg = [asyncio.create_task(stats.loop_lag()), asyncio.create_task(stats.run())]
    try:
        await stop.wait()
    finally:
        # stop accepting, then read what the producers still send until they close (they
        # were stopped first and close on exit); the flush below publishes all of it
        server.close()
        try:
            os.unlink(path)
        except OSError:
            pass
        await drain(hub, float(os.environ.get("BOOKS_DRAIN_SECONDS", 8)), name)
        for t in bg:
            t.cancel()
        writer.close()
        print(f"[{name}] stopped", flush=True)


async def drain(hub, seconds, name="books-writer"):
    """Wait until every connection has been read to EOF (or `seconds` passed)."""
    end = time.monotonic() + seconds
    while hub.sinks and time.monotonic() < end:
        await asyncio.sleep(0.02)
    if hub.sinks:
        print(f"[{name}] {len(hub.sinks)} connections still open after {seconds:.0f} s", flush=True)
        for s in list(hub.sinks):
            if s.transport is not None:
                s.transport.close()


def main():
    path = os.environ.get("BOOKS_SOCKET") or DEFAULT_SOCKET
    try:
        import uvloop

        factory = uvloop.new_event_loop
    except ImportError:
        factory = None
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(amain(path))


if __name__ == "__main__":
    sys.exit(main())
