"""Trades through the shared writer: frame codec, guard ownership, resend after writer loss,
write-failure acknowledgement (audit L2), per_worker fallback, stamping and receipt semantics of
conflated rows, schema migration."""

import asyncio
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))


from src.ingest.books_channel import (  # noqa: E402
    BooksClient,
    RoutedWriter,
    decode,
    encode_trade,
    route_books,
)
from src.ingest.books_writer import AckHub, Sink  # noqa: E402
from src.ingest.handlers import BookConflator, QuoteHandler  # noqa: E402
from src.ingest.stats import Stats  # noqa: E402
from src.questdb_writer import QuestDBWriter  # noqa: E402


def _writer(monkeypatch_env=None):
    """A real QuestDBWriter over a mocked SDK; returns (writer, row mock)."""
    p = mock.patch("questdb_writer.questdb.connect")
    conn = p.start()
    w = QuestDBWriter(host="questdb", verbose=False)
    w._time_ns = iter(range(1_000, 10**9, 7)).__next__
    return w, conn.return_value.sender.return_value.row, p


class Codec(unittest.TestCase):
    def test_trade_round_trip_with_contract_columns(self):
        frame = encode_trade(
            "OKX", "BTC-USDT-PERP", "buy", 100.5, 0.25, "t9", 1.5, 2.5,
            size_native=5.0, contract_size=0.01, notional_usd=25.125,
            size_unit="CONTRACTS", contract_type="linear",
        )  # fmt: skip
        kind, f = decode(memoryview(frame)[4:])
        self.assertEqual(kind, "trade")
        self.assertEqual((f["exchange"], f["symbol"], f["side"]), ("OKX", "BTC-USDT-PERP", "buy"))
        self.assertEqual((f["price"], f["size"], f["trade_id"]), (100.5, 0.25, "t9"))
        self.assertEqual((f["receipt"], f["exchange_ts"]), (2.5, 1.5))
        self.assertEqual(
            (f["size_native"], f["contract_size"], f["notional_usd"]), (5.0, 0.01, 25.125)
        )
        self.assertEqual((f["size_unit"], f["contract_type"]), ("CONTRACTS", "linear"))

    def test_trade_without_optionals(self):
        _, f = decode(memoryview(encode_trade("K", "B-U", "sell", 1.0, 2.0, None, None, 3.0))[4:])
        self.assertTrue(f["trade_id"].startswith("rx-3000000000-"))  # the producer's id
        self.assertIsNone(f["exchange_ts"])
        self.assertIsNone(f["size_native"])
        self.assertIsNone(f["size_unit"])
        self.assertEqual(f["receipt"], 3.0)


class WriterSide(unittest.TestCase):
    def setUp(self):
        self.w, self.row, self.patch = _writer()
        self.hub = AckHub()
        self.w.after_flush = self.hub.ack_all
        self.sink = Sink(self.w, Stats("t-books", "all", 0, self.w), self.hub)
        self.out = []
        self.sink.connection_made(
            NS(write=lambda b: self.out.append(b), close=lambda: self.out.append("closed"))
        )

    def tearDown(self):
        self.patch.stop()

    def trade(self, tid, receipt=1.0, sym="BTC-USD"):
        return encode_trade("KRAKEN", sym, "buy", 10.0, 1.0, tid, None, receipt)

    def stamps(self):
        return [c.kwargs["at"].value for c in self.row.call_args_list]

    def test_receipt_time_is_stored_untouched_and_stamps_increase(self):
        self.sink.data_received(self.trade("a", 1700000000.25) + self.trade("b", 1699999999.5))
        recs = [c.kwargs["columns"]["receipt_timestamp"].value for c in self.row.call_args_list]
        for got, want in zip(recs, [1700000000250000000, 1699999999500000000]):
            self.assertAlmostEqual(got, want, delta=1000)  # the producer's (float rounding)
        st = self.stamps()
        self.assertTrue(st[0] < st[1])  # stamped in append order, whatever the receipts say

    def test_writer_owns_the_replay_guard(self):
        self.sink.data_received(self.trade("a") + self.trade("a") + self.trade("b"))
        self.assertEqual(self.row.call_count, 2)
        self.assertEqual(self.w.replays_skipped, 1)
        self.assertEqual(self.sink.trades.skipped, 1)
        self.assertEqual(self.sink.trades.rows, 2)

    def test_resend_after_writer_loss_creates_no_duplicate(self):
        """The producer resends frames the writer already applied (ack lost with the
        connection): a second connection sees the same ids and drops them."""
        self.sink.data_received(self.trade("a") + self.trade("b"))
        sink2 = Sink(self.w, Stats("t2", "all", 0, self.w), self.hub)
        sink2.connection_made(NS(write=lambda b: None, close=lambda: None))
        sink2.data_received(self.trade("a") + self.trade("b") + self.trade("c"))
        ids = [c.kwargs["columns"]["trade_id"] for c in self.row.call_args_list]
        self.assertEqual(ids, ["a", "b", "c"])

    def test_failed_write_is_not_acknowledged_and_not_marked_seen(self):
        """Audit L2: a frame whose write raised was acked as applied. Now the frames before it
        are acked, the connection closes, the producer resends it, and (audit L1) its id was not
        remembered, so the resend is written."""
        self.row.side_effect = [None, RuntimeError("sender down"), None, None]
        self.sink.data_received(self.trade("a") + self.trade("b") + self.trade("c"))
        self.assertEqual(self.out[-1], "closed")
        acks = [struct.unpack("<Q", b)[0] for b in self.out if isinstance(b, bytes)]
        self.assertEqual(acks, [1])  # only "a"
        sink2 = Sink(self.w, Stats("t2", "all", 0, self.w), self.hub)
        sink2.connection_made(NS(write=lambda b: None, close=lambda: None))
        sink2.data_received(self.trade("b") + self.trade("c"))
        ids = [c.kwargs["columns"]["trade_id"] for c in self.row.call_args_list]
        self.assertEqual(ids, ["a", "b", "b", "c"])  # b: failed once, then written

    def test_a_poison_row_is_skipped_after_three_failures(self):
        """The sender keeps writing other producers' rows, only this frame fails."""
        good = iter(range(100))

        def row(table, symbols, columns, at):
            if columns["trade_id"] == "p":
                raise RuntimeError("this row never works")

        self.row.side_effect = row
        other = Sink(self.w, Stats("o", "all", 0, self.w), self.hub)
        other.connection_made(NS(write=lambda b: None, close=lambda: None))
        for _ in range(2):
            s = Sink(self.w, Stats("t", "all", 0, self.w), self.hub)
            s.connection_made(NS(write=lambda b: None, close=lambda: None))
            s.data_received(self.trade("p"))
            self.assertEqual(s.applied, 0)
            other.data_received(self.trade(f"g{next(good)}"))  # the sender works
        s = Sink(self.w, Stats("t", "all", 0, self.w), self.hub)
        s.connection_made(NS(write=lambda b: None, close=lambda: None))
        s.data_received(self.trade("p"))
        self.assertEqual(s.applied, 1)
        self.assertEqual(s.trades.skipped, 1)

    def test_value_errors_are_skipped_and_acknowledged(self):
        self.row.side_effect = [ValueError("bad"), None]
        self.sink.data_received(self.trade("a") + self.trade("b"))
        self.assertEqual(self.sink.applied, 2)
        self.assertEqual(self.sink.trades.skipped, 1)


class Producer(unittest.TestCase):
    def test_routed_writer_sends_trades_and_keeps_no_guard(self):
        sent = []
        client = NS(send_trade=lambda *a, **k: sent.append((a, k)), close=lambda: None)
        w = RoutedWriter(NS(), client)
        self.assertTrue(w.write_trade_fields("K", "BTC-USD", "buy", 1.0, 2.0, "x", 1.0, 2.0))
        self.assertTrue(w.write_trade_fields("K", "BTC-USD", "buy", 1.0, 2.0, "x", 1.0, 2.0))
        self.assertEqual(len(sent), 2)  # the writer drops the repeat, not the producer
        self.assertTrue(
            w.write_trade(
                {"exchange": "K", "symbol": "S", "side": "buy", "price": 1.0, "amount": 2.0,
                 "id": "y", "timestamp": 1.0, "receipt_timestamp": 2.0, "size_unit": "USD"}
            )
        )  # fmt: skip
        self.assertEqual(sent[2][0][7], 2.0)  # receipt
        self.assertEqual(sent[2][1]["size_unit"], "USD")
        self.assertEqual(w.seed_seen_trades(exchanges=["K"]), 0)

    def test_per_worker_fallback_writes_trades_itself(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("BOOKS_SOCKET", None)
            w = NS()
            self.assertIs(route_books(w), w)  # no socket: the process writes its own rows
        pw, row, patch = _writer()
        try:
            self.assertTrue(pw.write_trade_fields("K", "S", "buy", 1.0, 1.0, "i", None, 5.0))
            self.assertFalse(pw.write_trade_fields("K", "S", "buy", 1.0, 1.0, "i", None, 6.0))
            self.assertEqual(row.call_count, 1)  # its own guard
            cols = row.call_args.kwargs["columns"]
            self.assertEqual(cols["receipt_timestamp"].value, 5_000_000_000)
        finally:
            patch.stop()

    def test_client_resend_after_lost_connection_keeps_trade_frames(self):
        c = BooksClient(path="/nonexistent", label="t")
        c.send_trade("K", "S", "buy", 1.0, 1.0, "i", None, 5.0)
        self.assertEqual(c.backlog, 1)  # unacknowledged until the writer acks
        c.close(drain_s=0)


class Receipt(unittest.TestCase):
    """Conflated rows carry the receipt time of the NEWEST update they contain."""

    def test_book_conflation_keeps_newest_receipt(self):
        rows = []
        w = NS(write_orderbook=lambda book, receipt, depth=20: rows.append(receipt) or True)
        st = Stats("t", "v", 1, NS())
        h = BookConflator(w, st, interval_ms=50)
        book = NS(exchange="K", symbol="S", timestamp=None)

        async def run():
            await h(book, 100.00)  # written at once
            await h(book, 100.01)
            await h(book, 100.03)  # newest inside the interval
            h.tick(now=100.06)

        asyncio.run(run())
        self.assertEqual(rows, [100.00, 100.03])  # not the emit time 100.06

    def test_quote_conflation_keeps_newest_receipt(self):
        rows = []
        w = NS(write_quote=lambda *a: rows.append(a))
        h = QuoteHandler(w, Stats("t", "v", 1, NS()), conflate_ms=50)

        def q(bid, ts):
            return NS(exchange="K", symbol="S", bid=bid, ask=bid + 1, raw=None, timestamp=ts)

        async def run():
            await h(q(1.0, 99.0), 100.00)
            await h(q(2.0, 99.01), 100.01)
            await h(q(3.0, 99.02), 100.03)
            h.tick(now=100.06)

        asyncio.run(run())
        self.assertEqual([(r[2], r[7]) for r in rows], [(1.0, 100.00), (3.0, 100.03)])

    def test_perps_bbo_trailing_write_keeps_newest_receipt(self):
        from src import perps_feeds

        rows = []
        w = NS(write_bbo=lambda *a: rows.append(a))
        spec = NS(to_base=lambda price, size: size)
        now = [0.0]
        cb = perps_feeds.bbo_callback(w, {"S": spec}, interval=0.1, clock=lambda: now[0])

        def b(p):
            return NS(exchange="HL", symbol="S", bid_price=p, bid_size=1, ask_price=p + 1,
                      ask_size=1, timestamp=None)  # fmt: skip

        async def run():
            await cb(b(1.0), 50.0)  # first: written at once
            now[0] = 0.05
            await cb(b(2.0), 50.05)
            await cb(b(3.0), 50.08)
            await asyncio.sleep(0.07)  # the trailing timer fires

        asyncio.run(run())
        self.assertEqual([(r[2], r[7]) for r in rows], [(1.0, 50.0), (3.0, 50.08)])


class Migration(unittest.TestCase):
    def test_add_column_only_when_missing(self):
        import init_questdb_tables as init

        have = ["timestamp", "price", "exchange_timestamp"]
        missing = [c for c, _ in init.missing_columns(have, init.TRADES_EXTRA_COLUMNS)]
        self.assertIn("receipt_timestamp", missing)
        have += [n for n, _ in init.TRADES_EXTRA_COLUMNS]
        self.assertEqual(list(init.missing_columns(have, init.TRADES_EXTRA_COLUMNS)), [])


if __name__ == "__main__":
    unittest.main()
