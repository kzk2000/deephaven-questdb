"""The writer channel (src/ingest/writer_channel.py, shared_writer.py): encoding, the producer's
buffering while the shared writer is down, delivery over a real Unix socket, routing."""

import asyncio
import os
import socket
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.ingest.config import build_plan  # noqa: E402
from src.ingest.shared_writer import AckHub, Sink, drain, watch_terminal  # noqa: E402
from src.ingest.stats import Stats  # noqa: E402
from src.ingest.supervisor import shared_writer_env  # noqa: E402
from src.ingest.writer_channel import (  # noqa: E402
    FrameParser,
    RoutedWriter,
    WriterClient,
    decode,
    encode_bbo,
    encode_book,
    route_rows,
)


def levels(n, base=100.0):
    return np.array([[base - i * 0.5 for i in range(n)], [1.0 + i * 0.1 for i in range(n)]])


class FakeQuestDB:
    """Stands in for QuestDBWriter: `flush()` is the SDK flush followed by the ack hook."""

    def __init__(self):
        self.books, self.bbos, self.rows, self.rejections = [], [], [], 0
        self.after_flush = None
        self.flushes = 0

    def flush(self, wait=False):
        self.flushes += 1
        if self.after_flush:
            self.after_flush()

    def write_orderbook_arrays(self, ex, sym, bids, asks, receipt, ets):
        self.books.append((ex, sym, bids.copy(), asks.copy(), receipt, ets))
        return True

    def write_bbo(self, *args):
        self.bbos.append(args)

    def write_row(self, *a, **k):
        self.rows.append((a, k))

    def extract_book(self, book, depth=20, size_fn=None):
        return levels(min(depth, 5)), levels(min(depth, 5), 101.0)


def make_sink(writer, hub=None):
    return Sink(writer, Stats("t-writer", "all", 0, writer), hub)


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


class SinkErrors(unittest.TestCase):
    def test_bad_length_keeps_the_good_frames_flushes_acks_and_closes(self):
        """The audit's finding: a bad stream raised AttributeError (no transport) and dropped the
        valid frames decoded in the same read."""
        q = FakeQuestDB()
        hub = AckHub()
        q.after_flush = hub.ack_all
        sink = make_sink(q, hub)
        out = []
        sink.connection_made(NS(write=lambda b: out.append(b), close=lambda: out.append("closed")))
        good = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        sink.data_received(good + good + b"\x00\x00\x00\x00" + good)
        self.assertEqual(len(q.bbos), 2)  # the frames before the break were applied
        self.assertEqual(out, [struct.pack("<Q", 2), "closed"])  # flushed, acked, then closed
        self.assertEqual(q.flushes, 1)

    def test_parser_returns_frames_before_the_error(self):
        good = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        frames, err = FrameParser().feed_partial(good + b"\xff\xff\xff\xff")
        self.assertEqual(len(frames), 1)
        self.assertIsInstance(err, ValueError)


class TerminalRejection(unittest.TestCase):
    """A Terminal QWP rejection (schema mismatch) poisons the SDK connection for every table,
    also after the schema is fixed (measured on the e2e stack: all four tables stopped until
    the writer restarted). The sink acknowledges nothing and closes; watch_terminal ends the
    process so the supervisor starts a fresh writer."""

    class Rejected(Exception):
        sender_error = NS(applied_policy=NS(name="Terminal"), message="cannot write DOUBLE")

    def test_terminal_row_error_closes_without_ack_and_marks_the_writer(self):
        q = FakeQuestDB()
        q.terminal_error = None
        rejected = self.Rejected("QWP schema mismatch")

        def note_error(e):
            if getattr(e, "sender_error", None) is not None:
                q.terminal_error = e.sender_error.message
                return True
            return False

        def bad_bbo(*a):
            raise rejected

        q.note_error, q.write_bbo = note_error, bad_bbo
        hub = AckHub()
        q.after_flush = hub.ack_all
        sink = make_sink(q, hub)
        out = []
        sink.connection_made(NS(write=lambda b: out.append(b), close=lambda: out.append("closed")))
        sink.data_received(encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0) * 3)
        self.assertEqual(out, ["closed"])  # no ack: the producer resends to the next writer
        self.assertEqual(q.flushes, 0)
        self.assertEqual(q.terminal_error, "cannot write DOUBLE")
        self.assertEqual(sink.bbo.skipped, 0)  # not treated as a poison row

    def test_watch_terminal_fires_once_the_writer_is_terminal(self):
        w = NS(terminal_error=None)
        got = []

        async def run():
            task = asyncio.create_task(watch_terminal(w, got.append, poll_s=0.01))
            await asyncio.sleep(0.05)
            self.assertEqual(got, [])
            w.terminal_error = "schema mismatch"
            await asyncio.wait_for(task, 1)

        asyncio.run(run())
        self.assertEqual(got, ["schema mismatch"])


class StatsSurfaceResent(unittest.TestCase):
    def test_report_writes_discarded_and_resent(self):
        q = FakeQuestDB()
        q.channel = NS(dropped=3, resent=7)
        st = Stats("w", "all", 0, q)
        st.channel("books")
        st.report(10.0)
        cols = q.rows[0][1]["columns"]
        self.assertEqual((cols["discarded"], cols["resent"]), (3, 7))

    def test_report_without_client_writes_none(self):
        q = FakeQuestDB()
        st = Stats("w", "all", 0, q)
        st.channel("trades")
        st.report(10.0)
        cols = q.rows[0][1]["columns"]
        self.assertIsNone(cols["resent"])


class SupervisorSettings(unittest.TestCase):
    def test_shared_writer_gets_the_plans_flush_and_stats_settings(self):
        cfg = {
            "defaults": {"flush_ms": 20, "stats_seconds": 3},
            "venues": [{"exchange": "KRAKEN", "symbols": ["BTC-USD"], "trades": True}],
        }
        env = shared_writer_env(build_plan(cfg).settings)
        self.assertEqual((env["QUESTDB_AUTO_FLUSH_MS"], env["STATS_SECONDS"]), ("20", "3.0"))
        self.assertIn("PATH", env)  # the rest of the environment is inherited


class Plan(unittest.TestCase):
    def test_flush_mode_setting(self):
        cfg = {"venues": [{"exchange": "KRAKEN", "symbols": ["BTC-USD"], "trades": True}]}
        self.assertEqual(build_plan(cfg).settings["flush_mode"], "adaptive")
        cfg["defaults"] = {"flush_mode": "Interval"}
        self.assertEqual(build_plan(cfg).settings["flush_mode"], "interval")
        cfg["defaults"] = {"flush_mode": "eager"}
        with self.assertRaises(ValueError):
            build_plan(cfg)

    def test_route_rows_always_wraps(self):
        w = object()
        os.environ.pop("WRITER_SOCKET", None)
        routed = route_rows(w, label="t")
        self.assertIsInstance(routed, RoutedWriter)
        routed.channel.close(drain_s=0)


class OverSocket(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "b.sock")

    def tearDown(self):
        self.dir.cleanup()

    async def serve(self, writer, ack_every=0.01):
        """A writer on the socket; its flush (and so the acks) runs every `ack_every` s."""
        loop = asyncio.get_running_loop()
        self.hub = AckHub()
        writer.after_flush = self.hub.ack_all
        if ack_every:
            self._flusher = asyncio.create_task(self._flush_loop(writer, ack_every))
        return await loop.create_unix_server(lambda: make_sink(writer, self.hub), path=self.path)

    async def _flush_loop(self, writer, every):
        while True:
            await asyncio.sleep(every)
            writer.flush()

    async def until(self, cond, timeout=3.0):
        end = asyncio.get_running_loop().time() + timeout
        while not cond():
            if asyncio.get_running_loop().time() > end:
                self.fail("timed out")
            await asyncio.sleep(0.01)

    async def test_rows_arrive_in_order(self):
        q = FakeQuestDB()
        server = await self.serve(q)
        c = WriterClient(self.path, label="t")
        for i in range(200):
            c.send_book("X", f"S{i}", levels(20), levels(20), float(i), 0.5)
            c.send_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, float(i))
        await self.until(lambda: len(q.books) == 200 and len(q.bbos) == 200)
        await self.until(lambda: c.backlog == 0)  # all acknowledged
        self.assertEqual([b[1] for b in q.books], [f"S{i}" for i in range(200)])
        self.assertEqual((c.sent, c.acked, c.dropped, c.backlog), (400, 400, 0, 0))
        c.close()
        server.close()

    async def test_buffers_while_writer_is_down_then_replays_in_order(self):
        c = WriterClient(self.path, label="t", retry_s=0.01)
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
        c = WriterClient(self.path, label="t", retry_s=0.01)
        for i in range(20):
            c.send_book("X", f"S{i}", levels(20), levels(20), float(i))
        await self.until(lambda: len(q1.books) == 20 and c.backlog == 0)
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
        c = WriterClient(self.path, max_bytes=one * 10 + 1, label="t")
        for i in range(25):
            c.send_book("X", f"S{i:02d}", levels(20), levels(20), float(i))
        self.assertEqual((c.backlog, c.dropped), (10, 15))
        q = FakeQuestDB()
        server = await self.serve(q)
        c._next_connect = 0.0
        c.pump()
        await self.until(lambda: len(q.books) == 10 and c.backlog == 0)
        self.assertEqual(q.books[0][1], "S15")  # the oldest were dropped
        c.close()
        server.close()

    async def test_close_drains_to_a_live_writer(self):
        q = FakeQuestDB()
        server = await self.serve(q)
        c = WriterClient(self.path, label="t")
        for i in range(30):
            c.send_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, float(i))
        # close() blocks the loop: run it in a thread so the writer (same loop) can answer
        await asyncio.get_running_loop().run_in_executor(None, lambda: c.close(drain_s=2.0))
        await self.until(lambda: len(q.bbos) == 30)
        self.assertEqual((c.dropped, c.backlog), (0, 0))
        server.close()

    # -- delivery guarantees ----------------------------------------------------------------
    async def test_rows_are_not_acked_before_the_flush(self):
        q = FakeQuestDB()
        server = await self.serve(q, ack_every=0)  # nothing flushes
        c = WriterClient(self.path, label="t")
        for i in range(30):
            c.send_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, float(i))
        await self.until(lambda: len(q.bbos) == 30)
        await asyncio.sleep(0.1)
        self.assertEqual((c.sent, c.acked, c.backlog), (30, 0, 30))
        q.flush()  # one flush, one ack message
        await self.until(lambda: c.backlog == 0)
        self.assertEqual(c.acked, 30)
        c.close()
        server.close()

    async def test_writer_killed_with_unread_and_unflushed_rows_loses_nothing(self):
        """The audit's probe: frames sit in the kernel buffer (or in the sender, unflushed) of a
        writer that dies. Nothing was acknowledged, so the next writer gets them all."""
        c = WriterClient(self.path, label="t", retry_s=0.01, max_bytes=10**9)
        # a writer that accepts, never reads, and dies
        dead = socket.socket(socket.AF_UNIX)
        dead.bind(self.path)
        dead.listen(8)
        for i in range(200):
            c.send_book("X", f"S{i:03d}", levels(20), levels(20), float(i))
        conn, _ = dead.accept()
        self.assertEqual((c.dropped, c.backlog), (0, 200))
        conn.close()
        dead.close()
        os.unlink(self.path)
        q = FakeQuestDB()
        server = await self.serve(q)  # the restarted writer
        c._next_connect = 0.0
        for i in range(200, 205):
            c.send_book("X", f"S{i:03d}", levels(20), levels(20), float(i))
        await self.until(lambda: len(q.books) >= 205, timeout=5)
        self.assertEqual([b[1] for b in q.books], [f"S{i:03d}" for i in range(205)])
        await self.until(lambda: c.backlog == 0)
        self.assertEqual(c.dropped, 0)
        c.close()
        server.close()

    async def test_crash_after_flush_before_ack_resends_at_most_the_unacked_rows(self):
        q1, q2 = FakeQuestDB(), FakeQuestDB()
        server = await self.serve(q1, ack_every=0)
        c = WriterClient(self.path, label="t", retry_s=0.01)
        for i in range(10):
            c.send_bbo("X", f"A{i}", 1.0, 1.0, 2.0, 1.0, None, float(i))
        await self.until(lambda: len(q1.bbos) == 10)
        q1.flush()
        await self.until(lambda: c.backlog == 0)  # first 10 acknowledged
        for i in range(10):
            c.send_bbo("X", f"B{i}", 1.0, 1.0, 2.0, 1.0, None, float(i))
        await self.until(lambda: len(q1.bbos) == 20)
        # flushed to QuestDB but the writer dies before it acks
        q1.after_flush = None
        q1.flush()
        server.close()
        for sink in list(self.hub.sinks):
            sink.transport.abort()
        if os.path.exists(self.path):
            os.unlink(self.path)
        server = await self.serve(q2)
        c._next_connect = 0.0
        c.pump()
        await self.until(lambda: len(q2.bbos) == 10 and c.backlog == 0, timeout=5)
        self.assertEqual([b[0:2] for b in q2.bbos][0], ("X", "B0"))  # only the unacked ones
        self.assertEqual((c.dropped, c.resent), (0, 10))
        c.close()
        server.close()

    async def test_graceful_stop_drains_every_connection_to_eof(self):
        q = FakeQuestDB()
        server = await self.serve(q, ack_every=0)
        clients = [WriterClient(self.path, label=f"t{i}") for i in range(3)]
        for k, c in enumerate(clients):
            for i in range(100):
                c.send_bbo("X", f"C{k}", 1.0, 1.0, 2.0, 1.0, None, float(i))
        await self.until(lambda: len(self.hub.sinks) == 3)  # long-lived connections
        server.close()  # SIGTERM: stop accepting
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(drain(self.hub, 5.0))
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())  # producers still connected
        # producers exit: they close their side after the kernel took everything
        for c in clients:
            await loop.run_in_executor(None, lambda c=c: c.close(drain_s=0.2))
        await asyncio.wait_for(task, 3)
        self.assertEqual(len(q.bbos), 300)  # nothing in the kernel buffers was lost
        self.assertFalse(self.hub.sinks)

    async def test_drain_gives_up_after_its_deadline(self):
        q = FakeQuestDB()
        server = await self.serve(q)
        c = WriterClient(self.path, label="t")
        c.send_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        await self.until(lambda: len(q.bbos) == 1)
        server.close()
        await drain(self.hub, 0.1)
        self.assertEqual(len(self.hub.sinks), 1)  # logged and closed by drain
        await self.until(lambda: c._sock is None, timeout=2)  # the client saw EOF
        c.close(drain_s=0.1)

    async def test_bad_frame_is_skipped_and_good_ones_survive(self):
        q = FakeQuestDB()
        server = await self.serve(q)
        r, w = await asyncio.open_unix_connection(self.path)
        good = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        bad = struct.pack("<I", 3) + b"\x09\x00\x00"  # unknown kind, sane length
        w.write(good + bad + good)
        await w.drain()
        await self.until(lambda: len(q.bbos) == 2)
        ack = await asyncio.wait_for(r.readexactly(8), 2)
        self.assertEqual(struct.unpack("<Q", ack)[0], 3)  # the skipped frame counts too
        w.close()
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
        w.write_bbo("KRAKEN", "BTC-USD", 1.0, 2.0, 1.5, 2.5, 3.0, 4.0)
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
