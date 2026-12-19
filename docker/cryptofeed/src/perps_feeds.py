"""
Feed callbacks of the perps process: cryptofeed trade / book / L1 objects -> QuestDB rows.

Every callback gets the venue's `specs` (perps.SizeSpec per symbol) and writes `size` in base
coin; trades also keep the venue's own number, multiplier and dollar notional (see perps.py).
`liquidity_callback` writes the throttled perps_liquidity row (liquidity.py) from the full
in-memory book. `aggregated_feed_class` subscribes Hyperliquid's price-aggregated books.

This module is a derived work of cryptofeed (subclass and adapted code), Copyright (C) 2017-2026
Bryant Moscon, AGPL-3.0-or-later with the section 7(b) attribution term:

    "This product includes software developed by Bryant Moscon (https://github.com/bmoscon/cryptofeed)"

See docker/cryptofeed/NOTICE.
"""

import asyncio
import time

import liquidity
import numpy as np

ORDERBOOK_DEPTH = 20  # levels per side written to the orderbooks table
LIQUIDITY_INTERVAL_SECONDS = 1.0  # at most one perps_liquidity row per instrument per second


def trade_callback(writer, specs, aliases=None):
    """Write a trade: `size` in base coin, plus native size, contract multiplier and notional."""

    aliases = aliases or {}

    async def on_trade(trade, receipt_timestamp):
        spec = specs.get(trade.symbol)
        if spec is None:
            return
        price = float(trade.price)
        native = float(trade.amount)
        writer.write_trade(
            {
                "exchange": trade.exchange,
                "symbol": aliases.get(trade.symbol, trade.symbol),
                "side": trade.side,
                "price": price,
                "amount": spec.to_base(price, native),
                "size_native": native,
                "size_unit": spec.native_unit,
                "contract_size": spec.multiplier,
                "contract_type": spec.contract_type,
                "notional_usd": spec.notional_usd(price, native),
                "id": trade.id,
                "timestamp": trade.timestamp,
                "receipt_timestamp": receipt_timestamp,
            }
        )

    return on_trade


def book_callback(writer, specs, aliases=None):
    """Write an order book snapshot with level sizes converted to base coin."""

    aliases = aliases or {}

    async def on_book(book, receipt_timestamp):
        spec = specs.get(book.symbol)
        if spec is None:
            return
        try:
            writer.write_orderbook(
                book,
                receipt_timestamp,
                depth=ORDERBOOK_DEPTH,
                size_fn=spec.to_base_array,
                symbol=aliases.get(book.symbol),
            )
        except Exception as e:  # keep the feed alive on a malformed update
            print(f"Error writing {book.exchange} {book.symbol} orderbook: {e}")

    return on_book


def bbo_callback(writer, specs, aliases=None, interval=0.1, clock=time.monotonic):
    """Write best bid / ask (cryptofeed L1Book) as a row of the bbo table, at most one per
    `interval` seconds per symbol. For venues whose full book channel updates only every ~10 s.

    The first update after a quiet interval is written at once; updates inside the interval keep
    only the latest and a timer writes it when the interval has passed, so the last state of a
    burst is never lost (it would otherwise wait for the next update, possibly seconds)."""

    aliases = aliases or {}
    last_emit = {}
    pending = {}  # symbol -> (book, receipt) not yet written; a timer is armed while it is set

    def emit(book, receipt_timestamp):
        spec = specs.get(book.symbol)
        last_emit[book.symbol] = clock()
        try:
            writer.write_bbo(
                book.exchange,
                aliases.get(book.symbol) or book.symbol,
                float(book.bid_price),
                float(spec.to_base(float(book.bid_price), float(book.bid_size))),
                float(book.ask_price),
                float(spec.to_base(float(book.ask_price), float(book.ask_size))),
                book.timestamp,
                receipt_timestamp,
            )
        except Exception as e:
            print(f"Error writing {book.exchange} {book.symbol} bbo: {e}")

    def flush(symbol):
        item = pending.pop(symbol, None)
        if item is not None:
            emit(*item)

    async def on_bbo(book, receipt_timestamp):
        if specs.get(book.symbol) is None:
            return
        wait = interval - (clock() - last_emit.get(book.symbol, float("-inf")))
        if wait <= 0:
            pending.pop(book.symbol, None)
            emit(book, receipt_timestamp)
            return
        if book.symbol not in pending:
            asyncio.get_running_loop().call_later(wait, flush, book.symbol)
        pending[book.symbol] = (book, receipt_timestamp)

    return on_bbo


def _side_arrays(side):
    """(prices, sizes) of one side of a cryptofeed order book as float arrays."""
    items = list(side.items())
    prices = np.fromiter((float(p) for p, _ in items), dtype=np.float64, count=len(items))
    sizes = np.fromiter((float(s) for _, s in items), dtype=np.float64, count=len(items))
    return prices, sizes


def deep_book_callback(deep_books, n_sig_figs):
    """Store an aggregated book (venue nSigFigs subscription) for the liquidity callback."""

    async def on_book(book, receipt_timestamp):
        bid_prices, bid_sizes = _side_arrays(book.book.bids)
        ask_prices, ask_sizes = _side_arrays(book.book.asks)
        deep_books.update(
            book.symbol, n_sig_figs, bid_prices, bid_sizes, ask_prices, ask_sizes, receipt_timestamp
        )

    return on_book


def aggregated_feed_class(feed_class, n_sig_figs):
    """A Hyperliquid feed subscribed to `nSigFigs` price-aggregated books.

    The venue serves 20 levels per side whatever the aggregation, so coarser prices reach
    further from the mid (BTC: ~2 bps raw, ~25 bps at 4 figures, ~250 bps at 3). cryptofeed
    offers no way to pass the option, hence the subclass.
    """
    import json

    class Aggregated(feed_class):
        async def subscribe(self, conn):
            self._reset()
            for channel, symbols in conn.subscription.items():
                for symbol in symbols:
                    await conn.write(
                        json.dumps(
                            {
                                "method": "subscribe",
                                "subscription": {
                                    "type": channel,
                                    "coin": symbol,
                                    "nSigFigs": n_sig_figs,
                                },
                            }
                        )
                    )

    Aggregated.__name__ = f"{feed_class.__name__}Agg{n_sig_figs}"
    return Aggregated


def liquidity_callback(
    writer,
    specs,
    interval=LIQUIDITY_INTERVAL_SECONDS,
    clock=time.monotonic,
    table="perps_liquidity",
    aliases=None,
    deep_books=None,
):
    """Throttled spread / depth-within-N-bps / slippage metrics from the full in-memory book.

    Venues publish different amounts of book (Deribit all of it, OKX 400 levels per side), so
    each row also records how far from mid the published book reaches (bid/ask_reach_bps) and
    consumers can tell an exact bucket from a lower bound.
    """
    last_emit = {}
    aliases = aliases or {}

    async def on_book(book, receipt_timestamp):
        spec = specs.get(book.symbol)
        if spec is None:
            return
        key = (book.exchange, book.symbol)
        now = clock()
        if now - last_emit.get(key, float("-inf")) < interval:
            return
        last_emit[key] = now
        try:
            bid_prices, bid_sizes = _side_arrays(book.book.bids)
            ask_prices, ask_sizes = _side_arrays(book.book.asks)
            raw_reach = None
            receipt = receipt_timestamp
            if deep_books is not None and len(bid_prices) and len(ask_prices):
                # what the venue's own book covers exactly, before aggregated levels are added
                raw_reach = (float(bid_prices.min()), float(ask_prices.max()))
                # the metric is computed from these too: its receipt is the newest input's
                # (taken with the books under one lock)
                bid_prices, bid_sizes, ask_prices, ask_sizes, deep = deep_books.extend_with_receipt(
                    book.symbol, bid_prices, bid_sizes, ask_prices, ask_sizes
                )
                if deep is not None and receipt is not None:
                    receipt = max(receipt, deep)
            metrics = liquidity.compute_liquidity(
                bid_prices,
                spec.to_base_array(bid_prices, bid_sizes),
                ask_prices,
                spec.to_base_array(ask_prices, ask_sizes),
            )
            if metrics is None:
                return
            if raw_reach is not None:
                # Aggregated levels (venue nSigFigs books) are coarse: their depth is a lower
                # bound, so coverage stays the exact raw reach and buckets beyond it are
                # reported as lower bounds (never as exact)
                mid = metrics["mid"]
                metrics["bid_reach_bps"] = (mid - raw_reach[0]) / mid * 1e4
                metrics["ask_reach_bps"] = (raw_reach[1] - mid) / mid * 1e4
            # designated timestamp: the writer's stamp (commit order, like trades / orderbooks
            # / bbo); receipt_timestamp = receipt of the newest book update in the metric
            writer.write_liquidity(
                table,
                symbols={
                    "exchange": book.exchange,
                    "symbol": aliases.get(book.symbol, book.symbol),
                    "contract_type": spec.contract_type,
                },
                columns=metrics,
                exchange_timestamp=book.timestamp,
                receipt_timestamp=receipt or book.timestamp,
            )
        except Exception as e:  # never let a metrics error stop the feed
            print(f"Error computing {book.exchange} {book.symbol} liquidity: {e}")

    return on_book
