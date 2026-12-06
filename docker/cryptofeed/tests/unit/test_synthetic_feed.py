"""Unit tests for the synthetic outside feed (no QuestDB needed)."""

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/, for the utils package
from utils import synthetic_feed as feed  # noqa: E402

NOW = 1_700_000_000.0


def sample_trades(seed=1, n=200):
    rng = random.Random(seed)
    prices = {symbol: price for symbol, _, _, price in feed.INSTRUMENTS}
    return [feed.next_trade(rng, prices, NOW, "t", i) for i in range(n)]


def test_trades_follow_the_writer_contract():
    for t in sample_trades():
        assert t["exchange"] == feed.EXCHANGE
        assert t["amount"] > 0 and t["price"] > 0
        assert t["timestamp"] <= t["receipt_timestamp"] == NOW
        assert t["notional_usd"] == pytest.approx(t["price"] * t["amount"])
        if t["size_unit"] == "USD":
            assert t["size_native"] == pytest.approx(t["notional_usd"])
        else:
            assert t["size_native"] == pytest.approx(t["amount"])


def test_every_instrument_is_produced_with_its_contract_fields():
    seen = {(t["symbol"], t["contract_type"], t["size_unit"]) for t in sample_trades(n=2000)}
    assert seen == {(symbol, kind, unit) for symbol, kind, unit, _ in feed.INSTRUMENTS}


def test_trade_ids_are_unique():
    ids = [t["id"] for t in sample_trades(n=5000)]
    assert len(set(ids)) == len(ids)


def test_order_book_is_sorted_and_straddles_the_mid():
    book = feed.book_snapshot(random.Random(7), "BTC-USD", 67_000.0, NOW)
    bids, asks = list(book.book.bids), list(book.book.asks)
    assert len(bids) == len(asks) == feed.BOOK_DEPTH
    assert bids == sorted(bids, reverse=True)
    assert asks == sorted(asks)
    assert max(bids) < 67_000.0 < min(asks)
    assert all(size > 0 for size in [*book.book.bids.values(), *book.book.asks.values()])
