"""
Unit tests for the no-auth Coinbase Exchange feed override (src/coinbase.py) on recorded sample
messages (matches / level2_batch / ticker). Need cryptofeed (Python 3.13); skipped without it.
"""

import asyncio
import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent.parent / "src" / "coinbase.py"

MATCH = {
    "type": "match",
    "trade_id": 43736593,
    "maker_order_id": "2663b65f-b74e-4513-909d-975e3910cf22",
    "taker_order_id": "d058d737-87f1-4763-bbb4-c2ccf2a40bde",
    "side": "buy",
    "size": "0.01235647",
    "price": "8506.26000000",
    "product_id": "BTC-USD",
    "sequence": 5928276661,
    "time": "2018-05-21T00:26:05.585000Z",
}
TICKER = {
    "type": "ticker",
    "sequence": 5928281348,
    "product_id": "BTC-USD",
    "price": "8500.00000000",
    "best_bid": "8500",
    "best_ask": "8500.01",
    "side": "sell",
    "time": "2018-05-21T00:30:11.587000Z",
    "trade_id": 43736677,
    "last_size": "0.00241692",
}
SNAPSHOT = {
    "type": "snapshot",
    "product_id": "BTC-USD",
    "bids": [["8499.99", "1.5"], ["8499.50", "2"]],
    "asks": [["8500.01", "0.75"], ["8501.00", "3"]],
}
L2UPDATE = {
    "type": "l2update",
    "product_id": "BTC-USD",
    "time": "2018-05-21T00:30:12.100000Z",
    "changes": [
        ["buy", "8499.99", "0"],  # delete a level
        ["buy", "8499.00", "4"],  # new level
        ["sell", "8500.01", "0.5"],  # resize
        ["sell", "9999.00", "0"],  # delete of a level that does not exist: ignored
    ],
}


@pytest.fixture(scope="module")
def coinbase_module():
    pytest.importorskip("cryptofeed")
    spec = importlib.util.spec_from_file_location("coinbase_override", SRC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def feed(coinbase_module):
    """A feed without any REST symbol lookup; callbacks collect what the handlers emit."""
    f = coinbase_module.Coinbase(symbols=["BTC-USD"], channels=["trades"])
    f.exchange_symbol_to_std_symbol = lambda s: s
    f.events = []

    async def callback(channel, obj, receipt_timestamp):
        f.events.append((channel, obj, receipt_timestamp))

    async def book_callback(channel, book, receipt_timestamp, **kwargs):
        f.events.append((channel, book, receipt_timestamp, kwargs))

    f.callback = callback
    f.book_callback = book_callback
    return f


def handle(feed, msg, timestamp=1.5):
    asyncio.run(feed.message_handler(json.dumps(msg), None, timestamp))


def test_uses_the_public_exchange_feed_and_level2_batch(coinbase_module):
    cb = coinbase_module.Coinbase
    assert cb.websocket_endpoints[0].address == "wss://ws-feed.exchange.coinbase.com"
    assert coinbase_module.LEVEL2_PUBLIC_CHANNEL == "level2_batch"


def test_match_becomes_a_trade_with_the_taker_side(feed):
    from cryptofeed.defines import SELL, TRADES

    handle(feed, MATCH)
    channel, trade, receipt = feed.events[0]
    assert channel == TRADES and receipt == 1.5
    assert trade.symbol == "BTC-USD" and trade.id == "43736593"
    assert trade.side == SELL  # the message gives the maker side (buy): the taker sold
    assert trade.amount == Decimal("0.01235647") and trade.price == Decimal("8506.26")
    assert trade.timestamp == pytest.approx(1526862365.585)


def test_last_match_is_a_trade_too(feed):
    from cryptofeed.defines import BUY, TRADES

    handle(feed, {**MATCH, "type": "last_match", "side": "sell"})
    assert feed.events[0][0] == TRADES and feed.events[0][1].side == BUY


def test_ticker(feed):
    from cryptofeed.defines import TICKER as TICKER_CHANNEL

    handle(feed, TICKER)
    channel, ticker, _ = feed.events[0]
    assert channel == TICKER_CHANNEL and ticker.symbol == "BTC-USD"
    assert ticker.bid == Decimal("8500") and ticker.ask == Decimal("8500.01")
    assert ticker.timestamp == pytest.approx(1526862611.587)


def test_level2_snapshot_then_update(feed):
    from cryptofeed.defines import L2_BOOK

    handle(feed, L2UPDATE)  # before any snapshot: ignored
    assert feed.events == []

    handle(feed, SNAPSHOT)
    channel, book, _, _ = feed.events[0]
    assert channel == L2_BOOK
    assert dict(book.book.bids) == {Decimal("8499.99"): Decimal("1.5"), Decimal("8499.5"): 2}
    assert dict(book.book.asks)[Decimal("8500.01")] == Decimal("0.75")

    handle(feed, L2UPDATE)
    _, book, _, kwargs = feed.events[1]
    assert Decimal("8499.99") not in book.book.bids
    assert book.book.bids[Decimal("8499.00")] == Decimal("4")
    assert book.book.asks[Decimal("8500.01")] == Decimal("0.5")
    # the delta carries only real changes (the delete of a missing level is dropped)
    assert kwargs["delta"]["bid"] == [(Decimal("8499.99"), 0), (Decimal("8499.00"), Decimal("4"))]
    assert kwargs["delta"]["ask"] == [(Decimal("8500.01"), Decimal("0.5"))]
    assert kwargs["timestamp"] == pytest.approx(1526862612.1)


def test_control_and_unknown_messages_emit_nothing(feed):
    for t in ("subscriptions", "heartbeat", "activate", "error", "somethingnew"):
        handle(feed, {"type": t})
    assert feed.events == []


def test_subscribe_asks_for_level2_batch(feed):
    sent = []

    class Conn:
        async def write(self, data):
            sent.append(json.loads(data))

    feed.subscription = {"level2": ["BTC-USD"], "matches": ["BTC-USD"]}
    asyncio.run(feed.subscribe(Conn()))
    assert sent == [
        {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["level2_batch"]},
        {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]},
    ]


def test_setup_needs_no_rest_call_for_symbols(coinbase_module):
    """GET /products answers 503 in Coinbase maintenance: the feed must still resolve symbols."""
    cb = coinbase_module.Coinbase
    f = cb(symbols=["BTC-USD", "ETH-USD"], channels=["trades", "l2_book"])
    g = cb(symbols=["SOL-USD"], channels=["ticker"])  # another shard of the venue, same process

    async def no_http(*_a, **_k):
        raise AssertionError("REST must not be used")

    f.http_conn.read = no_http
    asyncio.run(f._setup())
    assert f.subscription == {"matches": ["BTC-USD", "ETH-USD"], "level2": ["BTC-USD", "ETH-USD"]}
    assert f.exchange_symbol_to_std_symbol("ETH-USD") == "ETH-USD"
    # the second feed resolves its own symbols, the first keeps its own
    asyncio.run(g._setup())
    assert g.subscription == {"ticker": ["SOL-USD"]}
    assert g.exchange_symbol_to_std_symbol("SOL-USD") == "SOL-USD"
    assert f.exchange_symbol_to_std_symbol("BTC-USD") == "BTC-USD"
