"""Exactly-once across a hard kill of the shared writer (shared_writer.py): resend flag, the
orderbooks / bbo / perps_liquidity resend guard and its seed, start-up order (spool confirmed,
WAL applied, then seed), acknowledgement after QuestDB's confirmation without a spool, the
perps_liquidity frame, DEDUP keys of the book tables."""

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

import init_questdb_tables as init  # noqa: E402
from liquidity import DeepBooks  # noqa: E402
from src.ingest import shared_writer  # noqa: E402
from src.ingest.shared_writer import AckHub, ResendGuard, Sink, prepare, wait_wal_applied  # noqa: E402
from src.ingest.stats import Stats  # noqa: E402
from src.ingest.writer_channel import (  # noqa: E402
    FLAG_RESEND,
    LIQUIDITY_COLUMNS,
    RoutedWriter,
    WriterClient,
    decode,
    encode_bbo,
    encode_book,
    encode_liquidity,
    flag_resend,
)
from src.questdb_writer import QuestDBWriter, ns_int  # noqa: E402


def levels(n, base=100.0):
    return np.array([[base - i * 0.5 for i in range(n)], [1.0 + i * 0.1 for i in range(n)]])


def _writer(env=None):
    p = mock.patch("questdb_writer.questdb.connect")
    conn = p.start()
    with mock.patch.dict("os.environ", env or {}, clear=False):
        w = QuestDBWriter(host="questdb", verbose=False)
    w._time_ns = iter(range(1_000, 10**9, 7)).__next__
    return w, conn.return_value.sender.return_value, p


class ResendFlag(unittest.TestCase):
    def test_flag_round_trip(self):
        frame = encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 5.0)
        kind, f = decode(memoryview(frame)[4:])
        self.assertEqual((kind, f["resend"]), ("bbo", False))
        flagged = flag_resend(frame)
        self.assertEqual(flagged[4] & FLAG_RESEND, FLAG_RESEND)
        self.assertEqual(len(flagged), len(frame))
        kind, f = decode(memoryview(flagged)[4:])
        self.assertEqual((kind, f["resend"], f["receipt"]), ("bbo", True, 5.0))
        self.assertIs(flag_resend(flagged), flagged)  # idempotent

    def test_lost_connection_flags_the_sent_frames_only(self):
        """The frames the writer may have stored are flagged; the half-sent and the unsent ones
        cannot have been stored and are not."""
        c = WriterClient(path="/nonexistent", max_bytes=10**6)
        frames = [encode_bbo("X", f"S{i}", 1.0, 1.0, 2.0, 1.0, None, 1.0) for i in range(4)]
        c._q.extend(frames)
        c._inflight, c._off = 2, 3
        c._disconnect()
        flags = [f[4] & FLAG_RESEND for f in c._q]
        self.assertEqual(flags, [FLAG_RESEND, FLAG_RESEND, 0, 0])
        self.assertEqual(c.resent, 2)


class Guard(unittest.TestCase):
    def setUp(self):
        self.w, self.sender, self.patch = _writer()
        self.hub = AckHub()
        self.sink = Sink(self.w, Stats("t", "all", 0, self.w), self.hub)
        self.sink.connection_made(NS(write=lambda b: None, close=lambda: None))

    def tearDown(self):
        self.patch.stop()

    def tables(self):
        return [c.args[0] for c in self.sender.row.call_args_list]

    def test_a_flagged_resend_of_a_stored_row_is_dropped(self):
        book = encode_book("K", "BTC-USD", levels(3), levels(3, 101.0), 1.25)
        bbo = encode_bbo("K", "BTC-USD", 1.0, 1.0, 2.0, 1.0, None, 1.5)
        self.sink.data_received(book + bbo)
        # new connection after a lost one: the producer resends both, flagged, plus a new row
        s2 = Sink(self.w, Stats("t2", "all", 0, self.w), self.hub)
        s2.connection_made(NS(write=lambda b: None, close=lambda: None))
        new = encode_bbo("K", "BTC-USD", 1.0, 1.0, 2.0, 1.0, None, 1.75)
        s2.data_received(flag_resend(book) + flag_resend(bbo) + flag_resend(new))
        self.assertEqual(self.tables(), ["orderbooks", "bbo", "bbo"])
        self.assertEqual(self.hub.guard.dropped, 2)
        self.assertEqual(s2.applied, 3)  # dropped frames are acknowledged too

    def test_an_unflagged_row_is_never_checked(self):
        bbo = encode_bbo("K", "BTC-USD", 1.0, 1.0, 2.0, 1.0, None, 1.5)
        self.sink.data_received(bbo + bbo)  # same key twice, not a resend: both are written
        self.assertEqual(self.tables(), ["bbo", "bbo"])

    def test_seeded_keys_catch_a_predecessors_rows(self):
        """After a restart the guard holds what the killed writer stored (read from QuestDB)."""
        receipt = 1700000000.123456
        self.hub.guard.add(("book", "K", "BTC-USD", ns_int(receipt)))
        frame = flag_resend(encode_book("K", "BTC-USD", levels(2), levels(2), receipt))
        self.sink.data_received(frame)
        self.assertEqual(self.tables(), [])

    def test_liquidity_rows_are_guarded_and_stamped(self):
        cols = {c: 1.0 for c in LIQUIDITY_COLUMNS}
        cols["bid_levels"], cols["buy_slip_bps_5m"] = 7, None
        frame = encode_liquidity("OKX", "BTC-USDT-PERP", "linear", cols, 9.5, 10.25)
        self.sink.data_received(frame)
        s2 = Sink(self.w, Stats("t2", "all", 0, self.w), self.hub)
        s2.connection_made(NS(write=lambda b: None, close=lambda: None))
        s2.data_received(flag_resend(frame))
        self.assertEqual(self.tables(), ["perps_liquidity"])
        call = self.sender.row.call_args
        c = call.kwargs["columns"]
        self.assertEqual(c["bid_levels"], 7)
        self.assertIsInstance(c["bid_levels"], int)
        self.assertNotIn("buy_slip_bps_5m", c)  # NULL
        self.assertEqual(c["receipt_timestamp"].value, ns_int(10.25))
        self.assertEqual(c["exchange_timestamp"].value, ns_int(9.5))
        self.assertEqual(call.kwargs["symbols"]["contract_type"], "linear")
        self.assertEqual(call.kwargs["at"].value, 1_000)  # the writer's stamp, not exchange time

    def test_capacity_evicts_the_oldest(self):
        g = ResendGuard(capacity=2)
        a, b, c = (("book", k) for k in "abc")
        for k in (a, b, c):
            g.add(k)
        self.assertEqual((len(g), a in g, c in g), (2, False, True))

    def test_seed_reads_the_window_before_each_tables_newest_row(self):
        queries = []

        def sql(q):
            queries.append(q)
            if q.startswith("SELECT max"):
                return {"dataset": [["2026-12-13T10:00:00.000000000Z"]]}
            return {"dataset": [["K", "S", 3], ["K", "S", 2]]}  # newest first

        g = ResendGuard()
        n = g.seed(sql, (("book", "orderbooks"),), seconds=60)
        self.assertEqual(n, 2)
        self.assertIn(("book", "K", "S", 2), g)
        self.assertEqual(list(g._seen["book"])[-1], ("book", "K", "S", 3))  # newest evicted last
        self.assertIn(
            "dateadd('s', -60, '2026-12-13T10:00:00.000000000Z'::timestamp_ns)", queries[1]
        )
        self.assertIn("ORDER BY timestamp DESC", queries[1])

    def test_seed_of_a_missing_table_loads_nothing(self):
        g = ResendGuard()
        self.assertEqual(g.seed(lambda q: {"error": "table does not exist"}), 0)


class StartUp(unittest.TestCase):
    def test_order_is_confirm_then_wal_then_seed(self):
        calls = []
        w = mock.MagicMock(trades_table="trades", orderbooks_table="orderbooks", bbo_table="bbo")
        w.wait_confirmed.side_effect = lambda **k: calls.append("confirm") or True
        w.seed_seen_trades.side_effect = lambda: calls.append("seed_trades") or 0
        hub = AckHub()
        hub.guard.seed = lambda *a, **k: calls.append("seed_books") or 0
        with mock.patch.object(
            shared_writer, "wait_wal_applied", lambda *a: calls.append("wal") or True
        ):
            prepare(w, hub, wait_s=1)
        self.assertEqual(calls, ["confirm", "wal", "seed_trades", "seed_books"])

    def test_wal_wait_needs_applied_and_a_still_sequencer(self):
        answers = iter(
            [
                [["trades", 4, 5]],  # not applied
                [["trades", 5, 5]],  # applied, first sight of 5
                [["trades", 6, 6]],  # a late commit of the predecessor moved it
                [["trades", 6, 6]],
                [["trades", 6, 6]],
            ]
        )
        seen = []
        ok = wait_wal_applied(
            lambda q: seen.append(q) or {"dataset": next(answers)}, ["trades"], 5, poll_s=0
        )
        self.assertTrue(ok)
        self.assertEqual(len(seen), 5)

    def test_wal_wait_times_out(self):
        self.assertFalse(
            wait_wal_applied(lambda q: {"dataset": [["t", 1, 2]]}, ["t"], 0.05, poll_s=0.01)
        )

    def test_wait_confirmed_follows_the_fsn_watermarks(self):
        w, sender, p = _writer()
        try:
            sender.published_fsn.side_effect = [631, 631, 631]
            sender.acked_fsn.side_effect = [377, 600, 631]
            self.assertTrue(w.wait_confirmed(timeout=5, poll_s=0))
            self.assertEqual(sender.acked_fsn.call_count, 3)
            sender.published_fsn.side_effect = sender.acked_fsn.side_effect = None
            sender.published_fsn.return_value = None  # empty spool
            sender.acked_fsn.return_value = None
            self.assertTrue(w.wait_confirmed(timeout=0))
            sender.published_fsn.return_value, sender.acked_fsn.return_value = 9, 3
            self.assertFalse(w.wait_confirmed(timeout=0.01, poll_s=0.001))
        finally:
            p.stop()


class ConfirmedAcks(unittest.TestCase):
    """Without a spool a frame is acknowledged only once QuestDB confirmed its flush."""

    def test_ack_waits_for_the_fsn(self):
        w, sender, p = _writer({"QUESTDB_SF_DIR": ""})
        try:
            self.assertFalse(w.spooled)
            hub = AckHub(w)
            self.assertTrue(hub.confirm)
            w.after_flush = hub.ack_all
            out = []
            sink = Sink(w, Stats("t", "all", 0, w), hub)
            sink.connection_made(NS(write=out.append, close=lambda: None))
            sender.published_fsn.return_value = 4
            sender.acked_fsn.return_value = 3
            sink.data_received(encode_bbo("X", "S", 1.0, 1.0, 2.0, 1.0, None, 1.0))
            w.flush()
            self.assertEqual(w.last_fsn, 4)
            self.assertEqual(out, [])  # published, not confirmed
            sender.acked_fsn.return_value = 4
            hub._poll()
            self.assertEqual(out, [struct.pack("<Q", 1)])
        finally:
            p.stop()

    def test_spool_mode_acks_after_the_flush(self):
        with tempfile.TemporaryDirectory() as d:
            w, sender, p = _writer({"QUESTDB_SF_DIR": d})
            try:
                self.assertTrue(w.spooled)
                self.assertFalse(AckHub(w).confirm)
            finally:
                p.stop()


class Liquidity(unittest.TestCase):
    def test_round_trip(self):
        cols = {c: float(i) for i, c in enumerate(LIQUIDITY_COLUMNS)}
        cols["mid"] = None
        kind, f = decode(
            memoryview(encode_liquidity("D", "BTC-PERP", "inverse", cols, None, 3.5))[4:]
        )
        self.assertEqual(kind, "liquidity")
        self.assertEqual(
            (f["exchange"], f["symbol"], f["contract_type"]), ("D", "BTC-PERP", "inverse")
        )
        self.assertIsNone(f["exchange_ts"])
        self.assertNotIn("mid", f["columns"])
        self.assertEqual(f["columns"]["ask_levels"], 1)

    def test_routed_writer_sends_perps_liquidity_through_the_channel(self):
        client = mock.MagicMock()
        inner = mock.MagicMock()
        rw = RoutedWriter(inner, client)
        sym = {"exchange": "D", "symbol": "S", "contract_type": "linear"}
        self.assertTrue(rw.write_liquidity("perps_liquidity", sym, {"mid": 1.0}, 1.0, 2.0))
        client.send_liquidity.assert_called_once_with("D", "S", "linear", {"mid": 1.0}, 1.0, 2.0)
        rw.write_liquidity("other", sym, {}, 1.0, 2.0)
        inner.write_liquidity.assert_called_once()

    def test_own_sender_stamps_and_keeps_receipt(self):
        w, sender, p = _writer()
        try:
            w.write_liquidity(
                "perps_liquidity", {"exchange": "D"}, {"mid": np.float64(2.0)}, 5.0, 6.0
            )
            kw = sender.row.call_args.kwargs
            self.assertEqual(kw["at"].value, 1_000)
            self.assertEqual(kw["columns"]["mid"], 2.0)
            self.assertEqual(kw["columns"]["receipt_timestamp"].value, ns_int(6.0))
        finally:
            p.stop()

    def test_deep_books_newest_receipt(self):
        t = [100.0]
        db = DeepBooks(max_age_seconds=10, clock=lambda: t[0])
        a = np.array([1.0])
        db.update("S", 4, a, a, a, a, receipt=50.0)
        db.update("S", 3, a, a, a, a, receipt=51.0)
        db.update("S", 2, a, a, a, a)  # no receipt given
        self.assertEqual(db.newest_receipt("S"), 51.0)
        t[0] = 200.0  # stale entries do not count
        self.assertIsNone(db.newest_receipt("S"))


class Dedup(unittest.TestCase):
    def test_book_tables_get_dedup_keys_only_when_they_differ(self):
        sqls = []

        def fake(host, port, sql):
            sqls.append(sql)
            if "table_columns" in sql:
                return {
                    "dataset": [
                        ["timestamp", True],
                        ["exchange", False],
                        ["receipt_timestamp", False],
                    ]
                }
            return {"ddl": "OK", "dataset": []}

        with mock.patch.object(init, "execute_sql", fake), mock.patch.object(init.time, "sleep"):
            self.assertTrue(init.ensure_dedup("h", 1, "bbo", init.BOOKS_DEDUP_KEYS))
        self.assertIn(
            "ALTER TABLE bbo DEDUP ENABLE UPSERT KEYS(timestamp, exchange, symbol, receipt_timestamp)",
            sqls,
        )
        sqls.clear()

        def same(host, port, sql):
            sqls.append(sql)
            return {"dataset": [[k, True] for k in init.BOOKS_DEDUP_KEYS] + [["bid", False]]}

        with mock.patch.object(init, "execute_sql", same):
            self.assertFalse(init.ensure_dedup("h", 1, "bbo", init.BOOKS_DEDUP_KEYS))
        self.assertFalse(any(s.startswith("ALTER") for s in sqls))

    def test_liquidity_ddl_has_the_receipt_columns(self):
        self.assertIn("receipt_timestamp TIMESTAMP_NS", init.PERPS_LIQUIDITY_DDL)
        self.assertIn("exchange_timestamp TIMESTAMP_NS", init.PERPS_LIQUIDITY_DDL)


if __name__ == "__main__":
    unittest.main()
