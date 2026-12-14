"""Review fixes of the shared ingest writer (books_writer.py / questdb_writer.py): no ack after a
failed flush, poison detection that a failing sender cannot trigger, per_worker server stamps,
a stamp clock seeded above the stored rows, a per-kind resend guard, producer-side `rx-` ids, a
discarded SDK buffer, adaptive flush without a loop, the socket unlink, ack coalescing and poll
backoff, DeepBooks receipts, and wait_confirmed on a recovered spool."""

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from liquidity import DeepBooks  # noqa: E402
from src.ingest import books_writer  # noqa: E402
from src.ingest.books_channel import (  # noqa: E402
    decode,
    encode_bbo,
    encode_book,
    encode_trade,
    flag_resend,
)
from src.ingest.books_writer import AckHub, ResendGuard, Sink, unlink_if_ours  # noqa: E402
from src.ingest.stats import Stats  # noqa: E402
from src.ingest.supervisor import per_worker_env  # noqa: E402
from src.questdb_writer import QuestDBWriter, batch_too_large, iso_to_ns, ns_int  # noqa: E402


def levels(n, base=100.0):
    return np.array([[base - i * 0.5 for i in range(n)], [1.0 + i * 0.1 for i in range(n)]])


def _writer(env=None, **kw):
    p = mock.patch("questdb_writer.questdb.connect")
    conn = p.start()
    with mock.patch.dict("os.environ", env or {}, clear=False):
        w = QuestDBWriter(host="questdb", verbose=False, **kw)
    w._time_ns = iter(range(1_000, 10**9, 7)).__next__
    return w, conn.return_value.sender.return_value, p


class Conn:
    """A fake transport: acks (u64) and "closed"."""

    def __init__(self):
        self.out = []

    def write(self, b):
        self.out.append(struct.unpack("<Q", b)[0])

    def close(self):
        self.out.append("closed")


class Base(unittest.TestCase):
    def setUp(self):
        self.w, self.sender, self.patch = _writer()
        self.hub = AckHub()
        self.w.after_flush = self.hub.ack_all

    def tearDown(self):
        self.patch.stop()

    def sink(self):
        s = Sink(self.w, Stats("t", "all", 0, self.w), self.hub)
        c = Conn()
        s.connection_made(c)
        return s, c

    def trade(self, tid, receipt=1.0):
        return encode_trade("KRAKEN", "BTC-USD", "buy", 10.0, 1.0, tid, None, receipt)

    def tables(self):
        return [c.args[0] for c in self.sender.row.call_args_list]


class NoAckAfterFailedFlush(Base):
    """1.1: a failed flush must not acknowledge the rows it may not have published."""

    def test_flush_raises_no_ack_and_every_frame_is_resent(self):
        s, c = self.sink()
        bbo = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        self.sender.row.side_effect = [None, None, RuntimeError("sender down")]
        self.sender.flush.side_effect = RuntimeError("flush failed")
        s.data_received(bbo + bbo + bbo)
        self.assertEqual(s.applied, 2)
        self.assertEqual(c.out, ["closed"])  # no ack at all
        # the producer (BooksClient) keeps every unacknowledged frame and resends all of them
        from src.ingest.books_channel import BooksClient

        client = BooksClient(path="/nonexistent", max_bytes=10**6)
        client._q.extend([bbo, bbo, bbo])
        client._inflight = 3
        client._disconnect()
        self.assertEqual((client.backlog, client.resent), (3, 3))

    def test_a_good_flush_acknowledges_through_after_flush(self):
        s, c = self.sink()
        bbo = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        self.sender.row.side_effect = [None, RuntimeError("sender down")]
        s.data_received(bbo + bbo)
        self.assertEqual(c.out, [1, "closed"])


class Poison(Base):
    """1.2: only a frame that fails while the sender writes other rows becomes poison."""

    def test_sender_failing_on_every_row_skips_nothing(self):
        self.sender.row.side_effect = RuntimeError("spool full")
        for _ in range(6):
            s, c = self.sink()
            s.data_received(self.trade("p") + self.trade("q"))
            self.assertEqual(s.applied, 0)
            self.assertEqual(c.out, ["closed"])
        self.assertEqual(s.trades.skipped, 0)

    def test_failures_are_bounded(self):
        for i in range(AckHub.MAX_FAILURES + 50):
            self.hub.ok_since_failure = True
            self.hub.note_failure(("trade", "X", "S", float(i)))
        self.assertEqual(len(self.hub.failures), AckHub.MAX_FAILURES)
        self.assertNotIn(("trade", "X", "S", 0.0), self.hub.failures)  # oldest evicted


class PerWorkerStamps(unittest.TestCase):
    """1.3: per_worker mode uses server stamps for orderbooks / bbo unless set explicitly."""

    def test_default_is_server_stamps(self):
        self.assertEqual(per_worker_env({})["QUESTDB_SERVER_TS"], "1")
        self.assertEqual(per_worker_env({"QUESTDB_SERVER_TS": ""})["QUESTDB_SERVER_TS"], "1")

    def test_an_explicit_value_wins(self):
        self.assertEqual(per_worker_env({"QUESTDB_SERVER_TS": "0"})["QUESTDB_SERVER_TS"], "0")


class SeedStamp(unittest.TestCase):
    """1.4: the stamp clock starts above the newest stored row."""

    def test_iso_to_ns(self):
        self.assertEqual(iso_to_ns("1970-01-01T00:00:01.000000002Z"), 1_000_000_002)
        self.assertEqual(iso_to_ns("1970-01-01T00:00:01.5Z"), 1_500_000_000)
        self.assertEqual(iso_to_ns("1970-01-01T00:00:02.000001Z"), 2_000_001_000)
        self.assertIsNone(iso_to_ns(None))

    def test_clock_behind_the_stored_rows(self):
        w, sender, p = _writer()
        try:
            answers = {
                "trades": "1970-01-01T00:00:05.000000000Z",
                "orderbooks": "1970-01-01T00:00:07.000000123Z",
                "bbo": None,
            }

            def sql(q):
                t = q.rsplit(" ", 1)[-1]
                if t == "perps_liquidity":
                    return None  # unreachable / missing: ignored
                return {"dataset": [[answers[t]]]}

            w.execute_sql = sql
            newest = w.seed_stamp(("trades", "orderbooks", "bbo", "perps_liquidity"))
            self.assertEqual(newest, 7_000_000_123)
            w._time_ns = lambda: 1_000  # host clock far behind
            self.assertEqual(w._stamp(), 7_000_000_124)
            self.assertEqual(w._stamp(), 7_000_000_125)
        finally:
            p.stop()

    def test_prepare_seeds_the_stamp(self):
        w = mock.MagicMock(trades_table="trades", orderbooks_table="orderbooks", bbo_table="bbo")
        hub = AckHub()
        hub.guard.seed = lambda *a, **k: 0
        with mock.patch.object(books_writer, "wait_wal_applied", lambda *a: True):
            books_writer.prepare(w, hub, wait_s=1)
        w.seed_stamp.assert_called_once_with(("trades", "orderbooks", "bbo", "perps_liquidity"))


class GuardPerKind(unittest.TestCase):
    """1.5: a seed above the capacity keeps the newest keys of every kind."""

    def test_seed_over_capacity(self):
        n_books = 100_050

        def sql(q):
            if q.startswith("SELECT max"):
                return {"dataset": [["2026-12-13T10:00:00.000000000Z"]]}
            if "FROM orderbooks" in q:
                return {"dataset": [["K", "S", i] for i in range(n_books, 0, -1)]}  # newest 1st
            if "FROM bbo" in q:
                return {"dataset": [["K", "S", i] for i in range(10, 0, -1)]}
            return {"dataset": [["K", "S", 1]]}

        g = ResendGuard(capacity=100_000)
        g.seed(sql)
        self.assertIn(("book", "K", "S", n_books), g)  # the newest book key survives
        self.assertNotIn(("book", "K", "S", 1), g)  # the oldest went
        self.assertIn(("bbo", "K", "S", 10), g)
        self.assertIn(("bbo", "K", "S", 1), g)
        self.assertIn(("liquidity", "K", "S", 1), g)
        self.assertEqual(len(g), 100_000 + 10 + 1)


class ProducerIds(Base):
    """1.6a: a trade without a venue id carries its `rx-` id from the producer."""

    def test_resend_of_an_idless_trade_is_recognised(self):
        frame = self.trade(None, receipt=2.5)
        kind, f = decode(memoryview(frame)[4:])
        self.assertTrue(f["trade_id"].startswith(f"rx-2500000000-{os.getpid()}-"))
        self.assertNotEqual(decode(memoryview(self.trade(None, 2.5))[4:])[1]["trade_id"],
                            f["trade_id"])  # fmt: skip
        s, _ = self.sink()
        s.data_received(frame)
        s2, _ = self.sink()
        s2.data_received(flag_resend(frame))
        self.assertEqual(self.tables(), ["trades"])
        self.assertEqual(self.w.replays_skipped, 1)


class TooLarge(Exception):
    code = NS(name="BatchTooLarge")


class DiscardedBuffer(Base):
    """1.6b: a BatchTooLarge that discarded the SDK buffer acknowledges none of its rows and
    forgets their guard keys, so the resends are written."""

    def test_discarded_rows_are_not_acked_and_resends_are_written(self):
        self.sender.__len__.return_value = 10**6  # nothing auto-flushed
        a, ca = self.sink()
        b, cb = self.sink()
        bbo = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.5)
        book = encode_book("X", "S", levels(2), levels(2), 1.75)
        a.data_received(bbo + self.trade("t1"))
        self.sender.row.side_effect = [None, TooLarge("3 buffered rows were discarded")]
        b.data_received(book + book)
        self.assertEqual(ca.out, ["closed"])
        self.assertEqual(cb.out, ["closed"])
        self.assertEqual(self.hub.sinks, set())
        self.w.flush()  # a later flush acknowledges nobody of those connections
        self.assertEqual((ca.out, cb.out), (["closed"], ["closed"]))
        self.assertEqual(len(self.hub.guard), 0)
        # the producers reconnect and resend everything, flagged: all of it is written again
        self.sender.row.side_effect = None
        self.sender.row.reset_mock()
        a2, _ = self.sink()
        a2.data_received(flag_resend(bbo) + flag_resend(self.trade("t1")))
        b2, _ = self.sink()
        b2.data_received(flag_resend(book))
        self.assertEqual(self.tables(), ["bbo", "trades", "orderbooks"])

    def test_rows_auto_flushed_by_the_sdk_stay_guarded(self):
        bbo1 = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        bbo2 = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 2.0)
        s, _ = self.sink()
        self.sender.__len__.return_value = 0  # the SDK published bbo1 inside row()
        s.data_received(bbo1)
        self.sender.__len__.return_value = 1
        s.data_received(bbo2)
        self.sender.row.side_effect = TooLarge("1 buffered row was discarded")
        s.data_received(bbo2)
        self.assertIn(("bbo", "X", "S", ns_int(1.0)), self.hub.guard)  # published: kept
        self.assertNotIn(("bbo", "X", "S", ns_int(2.0)), self.hub.guard)  # discarded: gone

    def test_a_row_too_large_on_its_own_is_skipped(self):
        s, c = self.sink()
        self.sender.row.side_effect = [TooLarge("does not fit in one frame on its own"), None]
        s.data_received(self.trade("x") + self.trade("y"))
        self.assertEqual(s.applied, 2)
        self.assertEqual(s.trades.skipped, 1)

    def test_classification(self):
        self.assertIsNone(batch_too_large(RuntimeError("x")))
        self.assertEqual(batch_too_large(TooLarge("2 buffered rows were discarded")), "discarded")
        self.assertEqual(batch_too_large(TooLarge("does not fit on its own")), "row")


class AdaptiveWithoutLoop(unittest.TestCase):
    """1.7: adaptive mode (SDK interval off) still flushes for sync callers."""

    def test_interval_rule_without_a_loop(self):
        w, sender, p = _writer(flush_mode="adaptive", auto_flush_interval_ms=50)
        try:
            self.assertIn("auto_flush_interval=off", w.conf)
            t = [100.0]
            w._clock = lambda: t[0]
            bbo = ("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
            w.write_bbo(*bbo)
            t[0] += 0.02
            w.write_bbo(*bbo)
            sender.flush.assert_not_called()
            t[0] += 0.04  # the first buffered row is 60 ms old
            w.write_bbo(*bbo)
            sender.flush.assert_called_once()
            t[0] += 0.01
            w.write_bbo(*bbo)  # a new buffer starts
            sender.flush.assert_called_once()
        finally:
            p.stop()


class SocketUnlink(unittest.TestCase):
    """1.8: the socket file is removed only if it is still ours."""

    def test_replaced_socket_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.sock")
            Path(path).write_text("old")
            ino = os.stat(path).st_ino
            Path(path + ".new").write_text("new")
            os.replace(path + ".new", path)  # a newer writer took the name
            unlink_if_ours(path, ino)
            self.assertTrue(os.path.exists(path))
            unlink_if_ours(path, os.stat(path).st_ino)
            self.assertFalse(os.path.exists(path))
            unlink_if_ours(path, 1)  # missing: no error


class ConfirmCoalescing(unittest.TestCase):
    """1.9: no spool: one pending entry per FSN, bounded, poll backs off."""

    def setUp(self):
        self.w, self.sender, self.patch = _writer({"QUESTDB_SF_DIR": ""})
        self.hub = AckHub(self.w)
        self.w.after_flush = self.hub.ack_all
        self.sink = Sink(self.w, Stats("t", "all", 0, self.w), self.hub)
        self.conn = Conn()
        self.sink.connection_made(self.conn)
        self.sender.acked_fsn.return_value = None  # outage: nothing confirmed

    def tearDown(self):
        self.patch.stop()

    def test_same_fsn_is_one_entry(self):
        bbo = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        self.sender.published_fsn.return_value = 7
        for _ in range(5):
            self.sink.data_received(bbo)
            self.w.flush()
        self.assertEqual(len(self.hub._pending), 1)
        self.assertEqual(self.hub._pending[0][1][self.sink], 5)
        self.sender.acked_fsn.return_value = 7
        self.hub._poll()
        self.assertEqual(self.conn.out, [5])

    def test_pending_is_bounded_and_never_acks_early(self):
        bbo = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0)
        for fsn in range(AckHub.MAX_PENDING + 20):
            self.sender.published_fsn.return_value = fsn
            self.sink.data_received(bbo)
            self.w.flush()
        self.assertEqual(len(self.hub._pending), AckHub.MAX_PENDING)
        self.sender.acked_fsn.return_value = 5  # frame 5 holds rows up to 6 only
        self.hub._poll()
        self.assertEqual(self.conn.out, [])  # merged into a later entry: delayed, not early
        self.sender.acked_fsn.return_value = 20
        self.hub._poll()
        self.assertEqual(self.conn.out, [21])

    def test_poll_backs_off_while_nothing_is_confirmed(self):
        self.hub._pending.append((3, {self.sink: 1}))
        delays = []
        for _ in range(10):
            self.hub._poll()
            delays.append(self.hub._delay)
        self.assertEqual(delays[0], 0.004)
        self.assertEqual(delays[-1], 0.1)
        self.sender.acked_fsn.return_value = 3
        self.hub._poll()
        self.assertEqual(self.hub._delay, 0.002)


class DeepReceipt(unittest.TestCase):
    """1.10: extend and its receipt come from one lock."""

    def test_receipt_of_the_books_used(self):
        t = [100.0]
        db = DeepBooks(max_age_seconds=10, clock=lambda: t[0])
        agg = np.array([90.0, 80.0]), np.array([1.0, 1.0]), np.array([110.0, 120.0])
        db.update("S", 4, agg[0], agg[1], agg[2], agg[1], receipt=50.0)
        t[0] = 105.0
        db.update("S", 3, agg[0], agg[1], agg[2], agg[1], receipt=55.0)
        raw = np.array([99.0]), np.array([1.0]), np.array([101.0]), np.array([1.0])
        *book, receipt = db.extend_with_receipt("S", *raw)
        self.assertEqual(receipt, 55.0)
        self.assertGreater(len(book[0]), 1)
        t[0] = 112.0  # the nSigFigs=4 book is stale now: not used, its receipt not either
        db.update("S", 3, agg[0], agg[1], agg[2], agg[1])  # newer book, no receipt given
        *_, receipt = db.extend_with_receipt("S", *raw)
        self.assertIsNone(receipt)
        self.assertEqual(len(db.extend("S", *raw)), 4)


class RecoveredSpool(unittest.TestCase):
    """Verify: right after connect a recovered spool reports its published FSN (measured with
    questdb 6.1.0, lazy_connect, server down: published_fsn() 2, acked_fsn() None in the new
    process), so wait_confirmed waits; True only for an empty spool or once acked."""

    def test_recovered_spool_waits_for_the_ack(self):
        w, sender, p = _writer()
        try:
            sender.published_fsn.return_value = 2
            sender.acked_fsn.return_value = None
            self.assertFalse(w.wait_confirmed(timeout=0.02, poll_s=0.001))
            sender.acked_fsn.return_value = 1
            self.assertFalse(w.wait_confirmed(timeout=0.02, poll_s=0.001))
            sender.acked_fsn.return_value = 2
            self.assertTrue(w.wait_confirmed(timeout=0.02, poll_s=0.001))
        finally:
            p.stop()


if __name__ == "__main__":
    unittest.main()
