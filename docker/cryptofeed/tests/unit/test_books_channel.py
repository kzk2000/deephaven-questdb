"""The books channel (src/ingest/books_channel.py, books_writer.py): encoding, the producer's
buffering while the shared writer is down, delivery over a real Unix socket, routing."""

import asyncio
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.ingest.books_channel import (  # noqa: E402
    BooksClient,
    FrameParser,
    RoutedWriter,
    decode,
    encode_bbo,
    encode_book,
    route_books,
)
from src.ingest.books_writer import Sink  # noqa: E402
from src.ingest.config import build_plan  # noqa: E402
from src.ingest.stats import Stats  # noqa: E402


def levels(n, base=100.0):
    return np.array([[base - i * 0.5 for i in range(n)], [1.0 + i * 0.1 for i in range(n)]])


class FakeQuestDB:
    def __init__(self):
        self.books, self.bbos, self.rows, self.rejections = [], [], [], 0

    def write_orderbook_arrays(self, ex, sym, bids, asks, receipt, ets):
        self.books.append((ex, sym, bids.copy(), asks.copy(), receipt, ets))
        return True

    def write_bbo(self, *args):
        self.bbos.append(args)

    def write_row(self, *a, **k):
        self.rows.append((a, k))

    def extract_book(self, book, depth=20, size_fn=None):
        return levels(min(depth, 5)), levels(min(depth, 5), 101.0)


def make_sink(writer):
    return Sink(writer, Stats("t-books", "all", 0, writer))


class Codec(unittest.TestCase):
    def test_book_round_trip_20_levels(self):
        bids, asks = levels(20), levels(20, 101.0)
        kind, f = decode(memoryview(encode_book("KRAKEN", "BTC-USD", bids, asks, 1.5, 1.25))[4:])
        self.assertEqual(kind, "book")
        self.assertEqual((f["exchange"], f["symbol"]), ("KRAKEN", "BTC-USD"))
        np.testing.assert_array_equal(f["bids"], bids)
        np.testing.assert_array_equal(f["asks"], asks)
        self.assertEqual((f["receipt"], f["exchange_ts"]), (1.5, 1.25))

    def test_book_without_exchange_time_and_empty_side(self):
        kind, f = decode(
            memoryview(encode_book("A", "B-C", levels(3), np.empty((2, 0)), 2.0, None))[4:]
        )
        self.assertIsNone(f["exchange_ts"])
        self.assertEqual(f["asks"].shape, (2, 0))

    def test_bbo_round_trip_with_missing_sizes(self):
        _, f = decode(
            memoryview(encode_bbo("OKX", "ETH-USDT", 10.0, None, 10.5, 3.0, None, 7.0))[4:]
        )
        self.assertEqual(
            (f["bid"], f["ask"], f["bid_size"], f["ask_size"]), (10.0, 10.5, None, 3.0)
        )
        self.assertIsNone(f["exchange_ts"])
        self.assertEqual(f["receipt"], 7.0)

    def test_parser_handles_fragments_and_coalesced_frames(self):
        stream = b"".join(
            [encode_book("E", f"S{i}", levels(20), levels(20), float(i)) for i in range(5)]
            + [encode_bbo("E", "S", 1.0, 2.0, 1.1, 2.1, None, 9.0)]
        )
        p, out = FrameParser(), []
        for i in range(0, len(stream), 7):  # 7-byte fragments
            out += p.feed(stream[i : i + 7])
        self.assertEqual([k for k, _ in out], ["book"] * 5 + ["bbo"])
        self.assertEqual([f["symbol"] for k, f in out if k == "book"], [f"S{i}" for i in range(5)])
        self.assertEqual(len(FrameParser().feed(stream)), 6)

    def test_parser_rejects_garbage(self):
        with self.assertRaises(ValueError):
            FrameParser().feed(b"\xff\xff\xff\xff\x01")


class Plan(unittest.TestCase):
    def test_books_writer_setting(self):
        cfg = {"venues": [{"exchange": "KRAKEN", "symbols": ["BTC-USD"], "trades": True}]}
        self.assertEqual(build_plan(cfg).settings["books_writer"], "shared")
        cfg["defaults"] = {"books_writer": "Shared"}
        self.assertEqual(build_plan(cfg).settings["books_writer"], "shared")
        cfg["defaults"] = {"books_writer": "nope"}
        with self.assertRaises(ValueError):
            build_plan(cfg)

    def test_route_books_only_when_enabled(self):
        w = object()
        os.environ.pop("BOOKS_SOCKET", None)
        self.assertIs(route_books(w), w)


class OverSocket(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "b.sock")

    def tearDown(self):
        self.dir.cleanup()

    async def serve(self, writer):
        loop = asyncio.get_running_loop()
        return await loop.create_unix_server(lambda: make_sink(writer), path=self.path)

    async def until(self, cond, timeout=3.0):
        end = asyncio.get_running_loop().time() + timeout
        while not cond():
            if asyncio.get_running_loop().time() > end:
                self.fail("timed out")
            await asyncio.sleep(0.01)

    async def test_rows_arrive_in_order(self):
        q = FakeQuestDB()
        server = await self.serve(q)
        c = BooksClient(self.path, label="t")
        for i in range(200):
            c.send_book("X", f"S{i}", levels(20), levels(20), float(i), 0.5)
            c.send_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, float(i))
        await self.until(lambda: len(q.books) == 200 and len(q.bbos) == 200)
        self.assertEqual([b[1] for b in q.books], [f"S{i}" for i in range(200)])
        self.assertEqual((c.sent, c.dropped, c.backlog), (400, 0, 0))
        c.close()
        server.close()

    async def test_buffers_while_writer_is_down_then_replays_in_order(self):
        c = BooksClient(self.path, label="t", retry_s=0.01)
        for i in range(50):  # no server yet
            c.send_book("X", f"S{i}", levels(20), levels(20), float(i))
        self.assertEqual((c.sent, c.backlog, c.dropped), (0, 50, 0))
        q = FakeQuestDB()
        server = await self.serve(q)
        c._next_connect = 0.0
        await self.until(lambda: len(q.books) == 50, timeout=5)
        self.assertEqual([b[1] for b in q.books], [f"S{i}" for i in range(50)])
        c.close()
        server.close()

    async def test_writer_restart_keeps_every_row(self):
        q1, q2 = FakeQuestDB(), FakeQuestDB()
        server = await self.serve(q1)
        c = BooksClient(self.path, label="t", retry_s=0.01)
        for i in range(20):
            c.send_book("X", f"S{i}", levels(20), levels(20), float(i))
        await self.until(lambda: len(q1.books) == 20)
        server.close()  # the writer process dies: stop accepting and drop connections
        c._sock.close()  # simulate the peer going away under the client
        for i in range(20, 60):
            c.send_book("X", f"S{i}", levels(20), levels(20), float(i))
        self.assertGreater(c.backlog, 0)
        server = await self.serve(q2)
        c._next_connect = 0.0
        await self.until(lambda: len(q1.books) + len(q2.books) >= 60, timeout=5)
        got = [b[1] for b in q1.books + q2.books]
        self.assertEqual(got, [f"S{i}" for i in range(60)])
        self.assertEqual(c.dropped, 0)
        c.close()
        server.close()

    async def test_backlog_is_bounded_and_drops_are_counted(self):
        one = len(encode_book("X", "S00", levels(20), levels(20), 0.0))
        c = BooksClient(self.path, max_bytes=one * 10 + 1, label="t")
        for i in range(25):
            c.send_book("X", f"S{i:02d}", levels(20), levels(20), float(i))
        self.assertEqual((c.backlog, c.dropped), (10, 15))
        q = FakeQuestDB()
        server = await self.serve(q)
        c._next_connect = 0.0
        c.pump()
        await self.until(lambda: len(q.books) == 10)
        self.assertEqual(q.books[0][1], "S15")  # the oldest were dropped
        c.close()
        server.close()

    async def test_close_drains_to_a_live_writer(self):
        q = FakeQuestDB()
        server = await self.serve(q)
        c = BooksClient(self.path, label="t")
        for i in range(30):
            c.send_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, float(i))
        c.close(drain_s=1.0)
        await self.until(lambda: len(q.bbos) == 30)
        server.close()


class Routing(unittest.TestCase):
    def test_routed_writer_sends_books_and_bbo_and_keeps_the_rest(self):
        sent = []
        client = NS(
            send_book=lambda *a: sent.append(("book", a)),
            send_bbo=lambda *a: sent.append(("bbo", a)),
            close=lambda: sent.append(("close",)),
        )
        inner = FakeQuestDB()
        inner.close = lambda: sent.append(("inner close",))
        w = RoutedWriter(inner, client)
        book = NS(exchange="KRAKEN", symbol="BTC-USD", timestamp=3.0)
        self.assertTrue(w.write_orderbook(book, 4.0, depth=5, symbol="BTC-USD-X"))
        w.write_quote("KRAKEN", "BTC-USD", 1.0, 2.0, 1.5, 2.5, 3.0, 4.0)
        w.write_row("ingest_stats", {}, {}, 1.0)
        w.close()
        (k1, a1), (k2, a2) = sent[:2]
        self.assertEqual(
            (k1, a1[0], a1[1], a1[4], a1[5]), ("book", "KRAKEN", "BTC-USD-X", 4.0, 3.0)
        )
        self.assertEqual(a1[2].shape, (2, 5))
        self.assertEqual((k2, a2[:6]), ("bbo", ("KRAKEN", "BTC-USD", 1.0, 2.0, 1.5, 2.5)))
        self.assertEqual(len(inner.rows), 1)  # ingest_stats stays on the worker's own sender
        self.assertEqual([s[0] for s in sent[2:]], ["close", "inner close"])
        self.assertEqual(inner.books, [])  # nothing written directly


if __name__ == "__main__":
    unittest.main()
