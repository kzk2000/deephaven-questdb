"""Scale-out ingest (src/ingest): planning, quote/book/trade handlers, stats. No network, no
cryptofeed: messages are plain objects with the attributes cryptofeed's types have."""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.ingest.config import Plan, build_plan  # noqa: E402
from src.ingest.handlers import BboHandler, BookConflator, TradeHandler, ticker_sizes  # noqa: E402
from src.ingest.stats import Stats  # noqa: E402


class FakeWriter:
    def __init__(self):
        self.trades, self.bbos, self.books, self.rows = [], [], [], []
        self.seen = set()
        self.rejections = 0

    def write_trade_fields(self, exchange, symbol, side, price, size, trade_id, ts, receipt):
        if trade_id and (exchange, symbol, trade_id) in self.seen:
            return False
        self.seen.add((exchange, symbol, trade_id))
        self.trades.append((exchange, symbol, side, price, size, trade_id, ts, receipt))
        return True

    def write_bbo(self, *row):
        self.bbos.append(row)

    def write_orderbook(self, book, receipt, depth=20):
        self.books.append((book.symbol, book.state, receipt))
        return True

    def write_row(self, table, symbols, columns, timestamp):
        self.rows.append((table, symbols, columns))


def run(coro):
    return asyncio.run(coro)


def stats():
    return Stats("t", "x", 1, FakeWriter())


class PlanTest(unittest.TestCase):
    CFG = {
        "defaults": {"max_symbols_per_connection": 3, "books": {"depth": 10, "interval_ms": 50}},
        "venues": [
            {
                "exchange": "BINANCE",
                "symbols": [f"S{i}-USDT" for i in range(10)],
                "trades": True,
                "bbo": {"conflate_ms": 20},
                "books": {"symbols": ["S0-USDT"], "options": {"max_depth": 50}},
            },
            {"exchange": "KRAKEN", "symbols": ["BTC-USD"], "trades": True},
        ],
        "processes": ["perps"],
    }

    def test_shards_and_packing(self):
        p = build_plan(self.CFG, cpu_count=3)
        self.assertEqual(len(p.workers), 2)  # cpus - 1
        shards = [s for w in p.workers for s in w]
        # 10 symbols in chunks of 3 -> 4 trades + 4 bbo shards; 1 books; 1 kraken trades
        self.assertEqual(sum(1 for s in shards if s.channel == "trades"), 5)
        self.assertEqual(sum(1 for s in shards if s.channel == "bbo"), 4)
        books = [s for s in shards if s.channel == "books"]
        self.assertEqual(books[0].options, {"max_depth": 50})
        self.assertEqual(books[0].params, {"depth": 10, "interval_ms": 50})
        all_syms = sorted(x for s in shards if s.channel == "bbo" for x in s.symbols)
        self.assertEqual(all_syms, sorted(f"S{i}-USDT" for i in range(10)))
        loads = [sum(s.weight for s in w) for w in p.workers]
        self.assertLessEqual(max(loads) - min(loads), max(s.weight for s in shards))  # balanced
        self.assertEqual(p.processes, ["perps"])

    def test_json_round_trip(self):
        p = build_plan(self.CFG, cpu_count=8)
        q = Plan.from_json(p.to_json())
        self.assertEqual(
            [[s.name for s in w] for w in p.workers], [[s.name for s in w] for w in q.workers]
        )

    def test_bad_config(self):
        with self.assertRaises(ValueError):
            build_plan({"venues": [{"exchange": "X", "trades": True}]})
        with self.assertRaises(ValueError):
            build_plan({"venues": [], "processes": ["nope"]})

    def test_renamed_keys_fail_with_the_new_name(self):
        with self.assertRaisesRegex(ValueError, "renamed to `processes:`"):
            build_plan({"venues": [], "legacy": ["perps"]})
        v = {"exchange": "X", "symbols": ["A-B"], "quotes": True}
        with self.assertRaisesRegex(ValueError, "renamed to `bbo:`"):
            build_plan({"venues": [v]})
        with self.assertRaisesRegex(ValueError, "renamed to `bbo:`"):
            build_plan({"venues": [], "defaults": {"quotes": {"conflate_ms": 0}}})

    def test_retired_writer_mode_fails(self):
        msg = "retired: the shared writer is the only ingest mode; remove the key"
        build_plan({"venues": [], "defaults": {"books_writer": "Shared"}}, env={})
        build_plan({"venues": []}, env={"BOOKS_WRITER": "shared"})
        with self.assertRaisesRegex(ValueError, msg):
            build_plan({"venues": [], "defaults": {"books_writer": "per_worker"}}, env={})
        with self.assertRaisesRegex(ValueError, msg):
            build_plan({"venues": []}, env={"BOOKS_WRITER": "per_worker"})


class BboTest(unittest.TestCase):
    def test_ticker_sizes_by_venue(self):
        cache = {}
        self.assertEqual(
            ticker_sizes({"b": "1", "B": "2", "a": "3", "A": "4"}, cache, "BINANCE"), (2.0, 4.0)
        )
        self.assertEqual(
            ticker_sizes({"best_bid_size": "5", "best_ask_size": "6"}, cache, "COINBASE"),
            (5.0, 6.0),
        )
        self.assertEqual(
            ticker_sizes({"bid_qty": 0.5, "ask_qty": 0.25}, cache, "KRAKEN"), (0.5, 0.25)
        )
        self.assertEqual(ticker_sizes({"bidSz": "7", "askSz": ""}, cache, "OKX"), (7.0, None))
        self.assertEqual(ticker_sizes({"price": "1"}, cache, "OTHER"), (None, None))
        self.assertEqual(ticker_sizes({"bidSz": "8"}, cache, "OKX"), (None, None))
        self.assertEqual(cache["BINANCE"], ("B", "A"))

    def test_skip_unchanged_and_l1(self):
        w, st = FakeWriter(), stats()
        h = BboHandler(w, st)
        t = NS(
            exchange="BINANCE",
            symbol="BTC-USDT",
            bid=100,
            ask=101,
            timestamp=1.0,
            raw={"B": "1", "A": "2"},
        )
        run(h(t, 1.01))
        run(h(t, 1.02))  # unchanged
        run(
            h(
                NS(
                    exchange="DERIBIT",
                    symbol="BTC-PERP",
                    bid_price=99,
                    bid_size=3,
                    ask_price=100,
                    ask_size=4,
                    timestamp=None,
                ),
                1.03,
            )
        )
        self.assertEqual(
            w.bbos,
            [
                ("BINANCE", "BTC-USDT", 100.0, 1.0, 101.0, 2.0, 1.0, 1.01),
                ("DERIBIT", "BTC-PERP", 99.0, 3.0, 100.0, 4.0, None, 1.03),
            ],
        )
        c = st.channel("bbo")
        self.assertEqual((c.msgs, c.rows, c.skipped), (3, 2, 1))

    def test_conflation_keeps_latest(self):
        w, st = FakeWriter(), stats()
        h = BboHandler(w, st, conflate_ms=100)

        def q(bid, r):
            return run(
                h(NS(exchange="X", symbol="A", bid=bid, ask=bid + 1, timestamp=None, raw={}), r)
            )

        q(1, 10.000)  # written (first)
        q(2, 10.020)  # pending
        q(3, 10.050)  # replaces pending
        h.tick(now=10.080)  # interval not over
        self.assertEqual([r[2] for r in w.bbos], [1.0])
        h.tick(now=10.101)
        self.assertEqual([r[2] for r in w.bbos], [1.0, 3.0])
        h.tick(now=11)  # nothing pending
        self.assertEqual(len(w.bbos), 2)
        self.assertEqual(st.channel("bbo").skipped, 1)


class BookTest(unittest.TestCase):
    def test_interval_and_final_state(self):
        w, st = FakeWriter(), stats()
        h = BookConflator(w, st, depth=5, interval_ms=100)
        book = NS(exchange="X", symbol="B", timestamp=None, state=0)
        for i, r in enumerate([0.000, 0.030, 0.060, 0.090]):
            book.state = i
            run(h(book, r))
        self.assertEqual([b[1] for b in w.books], [0])  # first written at once
        h.tick(now=0.099)
        self.assertEqual(len(w.books), 1)
        h.tick(now=0.100)
        self.assertEqual(
            [b[1] for b in w.books], [0, 3]
        )  # latest state, receipt of the last update
        self.assertEqual(w.books[-1][2], 0.090)
        book.state = 4
        run(h(book, 0.195))  # less than 100 ms since the actual flush at 0.100
        self.assertEqual([b[1] for b in w.books], [0, 3])
        book.state = 9
        run(h(book, 0.250))  # quiet interval passed: written at once
        self.assertEqual([b[1] for b in w.books], [0, 3, 9])


class TradeTest(unittest.TestCase):
    def test_fields_and_replays(self):
        w, st = FakeWriter(), stats()
        h = TradeHandler(w, st)
        t = NS(
            exchange="KRAKEN",
            symbol="BTC-USD",
            side="buy",
            price="100.5",
            amount="0.25",
            id="7",
            timestamp=5.0,
        )
        run(h(t, 5.2))
        run(h(t, 5.3))  # replay
        self.assertEqual(w.trades, [("KRAKEN", "BTC-USD", "buy", 100.5, 0.25, "7", 5.0, 5.2)])
        c = st.channel("trades")
        self.assertEqual((c.msgs, c.rows, c.skipped), (2, 1, 1))


class StatsTest(unittest.TestCase):
    def test_report_rows(self):
        w = FakeWriter()
        s = Stats("host-w0", "kraken/trades", 4, w, interval=10)
        c = s.channel("trades")
        for i in range(100):
            c.delay(i / 1000.0)
        c.msgs, c.rows = 500, 480
        s._lags = [0.001, 0.002, 0.050]
        s.report(10.0)
        table, symbols, cols = w.rows[0]
        self.assertEqual(
            (table, symbols), ("ingest_stats", {"worker": "host-w0", "channel": "trades"})
        )
        self.assertAlmostEqual(cols["msgs_per_s"], 50.0)
        self.assertAlmostEqual(cols["delay_p50_ms"], 50.0, delta=1.0)
        self.assertAlmostEqual(cols["delay_p99_ms"], 98.0, delta=1.0)
        self.assertAlmostEqual(cols["loop_lag_max_ms"], 50.0)
        c.msgs = 600
        s.report(10.0)
        self.assertAlmostEqual(w.rows[-1][2]["msgs_per_s"], 10.0)  # rate is per interval


if __name__ == "__main__":
    unittest.main()
