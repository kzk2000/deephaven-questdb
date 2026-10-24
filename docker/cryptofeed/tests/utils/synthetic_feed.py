"""Synthetic outside feed: simulated trades and order books written into QuestDB.

For testing the ingest path and the dashboards without venue access. Rows go through the same
QuestDBWriter that cryptofeed uses, so the schema, DEDUP keys, contract columns and receipt-time
timestamps match production. Every row is labelled exchange=SYNTH, so it is easy to tell apart.
This QuestDB build has no DELETE. To remove a run, find the hour partitions its rows landed in and
drop them, but only where no real rows share the hour:
    SELECT timestamp_floor('h', timestamp) AS hour, count() FROM trades
        WHERE exchange = 'SYNTH' SAMPLE BY 1h;
    ALTER TABLE trades DROP PARTITION LIST '2026-10-24T17';   -- and the same for orderbooks

Run from the repo root with the stack up (the writer needs numpy and the questdb SDK):
    uv run --no-project --with numpy==2.5.3 --with questdb==5.0.0 \\
        python3 -I docker/cryptofeed/tests/utils/synthetic_feed.py --seconds 120 --rate 40
"""

import argparse
import itertools
import math
import random
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

EXCHANGE = "SYNTH"
# (symbol, contract_type, size_unit, starting price): spot, linear perp and inverse perp
INSTRUMENTS = (
    ("BTC-USD", "spot", "BASE", 67_000.0),
    ("ETH-USD", "spot", "BASE", 3_300.0),
    ("BTC-USDT-PERP", "linear", "BASE", 67_050.0),
    ("ETH-USDT-PERP", "linear", "BASE", 3_302.0),
    ("BTC-USD-PERP", "inverse", "USD", 67_020.0),
)
BOOK_DEPTH = 20
TICK_BPS = 0.5


def step_price(rng, price):
    """Geometric random walk, a few tenths of a basis point per trade."""
    return price * math.exp(rng.gauss(0.0, 0.00003))


def trade_fields(rng, symbol, contract_type, size_unit, price, now, trade_id):
    """One trade in the dict shape QuestDBWriter.write_trade expects (see perps.py).

    `amount` is always base coin. For inverse contracts the venue quotes USD, so size_native is
    the USD notional and notional_usd = amount * price = size_native.
    """
    base = rng.lognormvariate(-1.0, 1.0)
    return {
        "exchange": EXCHANGE,
        "symbol": symbol,
        "side": "buy" if rng.random() < 0.5 else "sell",
        "price": price,
        "amount": base,
        "id": trade_id,
        "timestamp": now - rng.uniform(0.0, 0.05),  # venue time, a few ms before receipt
        "receipt_timestamp": now,
        "size_native": base * price if size_unit == "USD" else base,
        "size_unit": size_unit,
        "contract_size": 1.0,
        "contract_type": contract_type,
        "notional_usd": base * price,
    }


def next_trade(rng, prices, now, run, seq):
    """A trade on a random instrument; `prices` is updated in place."""
    symbol, contract_type, size_unit, _ = rng.choice(INSTRUMENTS)
    prices[symbol] = step_price(rng, prices[symbol])
    return trade_fields(
        rng, symbol, contract_type, size_unit, prices[symbol], now, f"synth-{run}-{seq}"
    )


def book_snapshot(rng, symbol, mid, now):
    """Order book with BOOK_DEPTH levels per side, bids descending and asks ascending."""
    bids, asks = {}, {}
    bid_px = ask_px = mid
    for _ in range(BOOK_DEPTH):
        bid_px *= 1.0 - TICK_BPS / 10_000 * (1.0 + rng.random())
        ask_px *= 1.0 + TICK_BPS / 10_000 * (1.0 + rng.random())
        bids[bid_px] = rng.lognormvariate(-0.5, 0.8)
        asks[ask_px] = rng.lognormvariate(-0.5, 0.8)
    return types.SimpleNamespace(
        exchange=EXCHANGE,
        symbol=symbol,
        timestamp=now - 0.01,
        book=types.SimpleNamespace(bids=bids, asks=asks),
    )


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--rate", type=float, default=40.0, help="trades per second, all instruments")
    ap.add_argument("--book-hz", type=float, default=1.0, help="order books per second per symbol")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9000, help="QuestDB HTTP and QWP WebSocket port")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args(argv)

    from questdb_writer import QuestDBWriter  # needs numpy and the questdb SDK

    rng = random.Random(args.seed)
    prices = {symbol: price for symbol, _, _, price in INSTRUMENTS}
    run, seq = int(time.time()), itertools.count(1)
    writer = QuestDBWriter(host=args.host, ilp_port=args.port, http_port=args.port, verbose=False)
    trades = books = 0
    t0 = time.time()
    trade_due = book_due = t0  # when the next trade and the next order-book round are due
    try:
        while (now := time.time()) - t0 < args.seconds:
            while trade_due <= now:  # Poisson arrivals at --rate per second
                writer.write_trade(next_trade(rng, prices, now, run, next(seq)))
                trades += 1
                trade_due += rng.expovariate(args.rate)
            while book_due <= now:
                for symbol, *_ in INSTRUMENTS:
                    book = book_snapshot(rng, symbol, prices[symbol], now)
                    writer.write_orderbook(
                        book, receipt_timestamp=now, depth=BOOK_DEPTH, symbol=symbol
                    )
                    books += 1
                book_due += 1.0 / args.book_hz
            time.sleep(0.001)
    finally:
        writer.flush(wait=True)
        writer.close()
    print(
        f"synthetic feed: {trades} trades, {books} order books in {time.time() - t0:.1f}s; "
        f"rejections={writer.rejections} replays_skipped={writer.replays_skipped}"
    )


if __name__ == "__main__":
    main()
