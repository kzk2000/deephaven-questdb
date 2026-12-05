"""The shared QuestDB writer for `orderbooks` and `bbo` (feeds.yaml `books_writer: shared`).

    python -m src.ingest.books_writer

Listens on a Unix socket (BOOKS_SOCKET), decodes the frames of src/ingest/books_channel.py
and appends them to ONE QWP sender (store-and-forward spool, sender id `ingest-books`), so every
producer's rows share the same flush and the same WAL commit. Reports its own rows/s,
loop lag and rejections to `ingest_stats` as worker `<host>-books`, channels `orderbooks` / `bbo`.
Started and restarted by the supervisor; producers buffer while it is down.
"""

import asyncio
import os
import socket
import sys

from src.ingest.books_channel import DEFAULT_SOCKET, FrameParser
from src.ingest.stats import Stats


class Sink(asyncio.Protocol):
    def __init__(self, writer, stats):
        self.writer, self.stats = writer, stats
        self.parser = FrameParser()
        self.books = stats.channel("orderbooks")
        self.bbo = stats.channel("bbo")

    def data_received(self, data):
        try:
            frames = self.parser.feed(data)
        except ValueError as e:
            print(f"[books-writer] bad stream, closing connection: {e}", flush=True)
            self.transport.close()
            return
        for kind, f in frames:
            try:
                self._apply(kind, f)
            except Exception as e:  # one bad row must not stop the stream
                print(f"[books-writer] row failed: {e}", flush=True)
                self.stats.channel("orderbooks" if kind == "book" else "bbo").skipped += 1

    def _apply(self, kind, f):
        w = self.writer
        if kind == "book":
            st = self.books
            args = (f["exchange"], f["symbol"], f["bids"], f["asks"], f["receipt"])
            write = lambda: w.write_orderbook_arrays(*args, f["exchange_ts"])  # noqa: E731
        else:
            st = self.bbo
            write = lambda: w.write_bbo(  # noqa: E731
                f["exchange"], f["symbol"], f["bid"], f["bid_size"], f["ask"], f["ask_size"],
                f["exchange_ts"], f["receipt"],
            )  # fmt: skip
        st.msgs += 1
        if f["exchange_ts"]:
            st.delay(f["receipt"] - f["exchange_ts"])
        if write() is False:
            st.skipped += 1
        else:
            st.rows += 1


async def amain(path):
    from src.questdb_writer import QuestDBWriter

    host = os.environ.get("QUESTDB_HOST") or (
        "questdb" if os.environ.get("IS_DOCKER") else "127.0.0.1"
    )
    name = f"{os.environ.get('INGEST_NAME') or socket.gethostname()}-books"
    writer = QuestDBWriter(host=host, sender_id="ingest-books")
    stats = Stats(name, "all", 0, writer, interval=float(os.environ.get("STATS_SECONDS", 10)))
    loop = asyncio.get_running_loop()
    tmp = f"{path}.{os.getpid()}"
    if os.path.exists(tmp):
        os.unlink(tmp)
    # bind a private name, then rename over the public one: producers never see a missing or
    # half-created socket, and a stale file from a killed predecessor is replaced
    server = await loop.create_unix_server(lambda: Sink(writer, stats), path=tmp, backlog=128)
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
        for t in bg:
            t.cancel()
        server.close()
        writer.close()
        try:
            os.unlink(path)
        except OSError:
            pass
        print(f"[{name}] stopped", flush=True)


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
