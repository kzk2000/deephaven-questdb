"""
BTC / ETH / SOL perpetual futures (linear and inverse) from Binance, Bybit, Deribit, Hyperliquid
and OKX.

Trades and L2 books go to the same `trades` / `orderbooks` tables as the spot feeds; Hyperliquid
(whose book channel is slow) also writes its best bid / ask to `bbo`.
`exchange` is BINANCE_FUTURES (USDT-M only), BYBIT, DERIBIT, HYPERLIQUID or OKX; `symbol` is
BTC-USD-PERP (inverse, coin margined) or BTC-USDT-PERP / BTC-USDC-PERP (linear).

`size` is normalized to base coin so it is comparable with spot. trades also keeps the venue's
own number (size_native, size_unit), the contract multiplier (contract_size, 1 for spot), the
margin type (contract_type: spot / linear / inverse) and the dollar notional (notional_usd);
see perps.py.

Per second and instrument it also writes `perps_liquidity` (spread, $ depth within 1..100 bps of
mid, slippage for $10k..$5m market orders) computed from the full in-memory book, which
QuestDB turns into the 1-minute view perps_liquidity_1m.

Bybit and Binance are streamed over WebSocket only (bybit_ws.py, binance_ws.py; their REST APIs
answer 403 / 451 in some regions). Venues that cannot be reached are skipped and re-probed every
PERP_REPROBE_SECONDS; the process exits when one becomes reachable and the supervisor restarts it,
so the venue is picked up without operator action.

Environment:
    PERP_VENUES            comma list from deribit,okx,binance_futures,bybit,hyperliquid
                           (default: all)
    PERP_REPROBE_SECONDS   seconds between re-probes of skipped venues (default 600, 0 = never)
"""

import contextlib
import logging
import os
import signal
import sys
import threading
import time

# make src/ modules (perps, questdb_writer) importable when run as a script
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import liquidity
import perps
from ingest.books_channel import route_books
from ingest.config import orderbooks_enabled
from perps_feeds import (
    aggregated_feed_class,
    bbo_callback,
    book_callback,
    deep_book_callback,
    liquidity_callback,
    trade_callback,
)
from questdb_writer import QuestDBWriter

BOOK_DEPTH = 0  # keep the whole book in memory (0 = unlimited) for the liquidity metrics
RETRY_SLEEP_SECONDS = 60


@contextlib.contextmanager
def quiet_loggers(*names):
    """Raise the named loggers above ERROR for the duration, then restore them.

    cryptofeed logs a full response body and two tracebacks for every refused request; a
    region-blocked venue is an expected condition here and we report it in one line instead.
    """
    loggers = [logging.getLogger(n) for n in names]
    previous = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        for lg, level in zip(loggers, previous):
            lg.setLevel(level)


def probe(venue):
    """(feed class, listed symbols, error) for a venue; error is None when reachable."""
    import cryptofeed.exchanges as cryptofeed_exchanges  # lazy: keeps this module importable

    if venue.feed_factory:
        import importlib

        module, function = venue.feed_factory.split(":")
        feed_class = getattr(importlib.import_module(module), function)()
    else:
        feed_class = getattr(cryptofeed_exchanges, venue.feed_class)
    try:
        with quiet_loggers("cryptofeed.connection", "cryptofeed.exchange"):
            return feed_class, feed_class.symbols(), None
    except Exception as e:
        return feed_class, None, f"{type(e).__name__}: {str(e)[:160]}"


def restart_cleanly(grace=10.0):
    """Stop this process the way the supervisor does (SIGTERM: the feed handler stops, then
    `main` closes the writer, which delivers the books channel backlog and the QuestDB buffer)
    instead of os._exit, which discarded both. If that has not finished after `grace` seconds,
    exit anyway. The supervisor restarts the process."""
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(grace)
    os._exit(0)


def watch_skipped(skipped, interval):
    """Exit when a skipped venue becomes reachable; the supervisor then restarts this process."""

    def loop():
        while True:
            time.sleep(interval)
            for name in list(skipped):
                _, available, error = probe(perps.VENUES[name])
                if error is None and available:
                    print(f"[perps] {name} is reachable now; restarting to pick it up")
                    sys.stdout.flush()
                    restart_cleanly()
                    return

    threading.Thread(target=loop, name="perps-reprobe", daemon=True).start()


def main():
    from cryptofeed import FeedHandler
    from cryptofeed.defines import L1_BOOK, L2_BOOK, TRADES

    names = perps.selected_venues(os.environ.get("PERP_VENUES"))
    reprobe = int(os.environ.get("PERP_REPROBE_SECONDS", "600"))
    books_on = orderbooks_enabled()
    if not books_on:
        print("[perps] INGEST_ORDERBOOKS=0: orderbooks rows are not written (liquidity still is)")
    writer = route_books(QuestDBWriter(), label="perps")
    # only this process's venues (stored exchange names equal the upper-cased venue keys)
    seeded = writer.seed_seen_trades(exchanges=[n.upper() for n in names])
    print(f"[perps] seeded {seeded} recent trade ids")

    handler = FeedHandler()
    enabled, skipped = {}, {}
    for name in names:
        venue = perps.VENUES[name]
        feed_class, available, error = probe(venue)
        specs = {}
        if error is None:
            try:
                specs = perps.build_specs(venue, available)
            except Exception as e:
                error = f"contract specs unavailable: {type(e).__name__}: {str(e)[:160]}"
        if error is not None or not specs:
            skipped[name] = error or "none of the wanted symbols are listed"
            print(f"[perps] SKIPPING {name}: {skipped[name]}")
            continue

        symbols = list(specs)
        deep_books = liquidity.DeepBooks() if venue.deep_sig_figs else None
        for n_sig_figs in venue.deep_sig_figs:
            handler.add_feed(
                aggregated_feed_class(feed_class, n_sig_figs)(
                    channels=[L2_BOOK],
                    symbols=symbols,
                    callbacks={L2_BOOK: [deep_book_callback(deep_books, n_sig_figs)]},
                )
            )
        handler.add_feed(
            feed_class(
                channels=[TRADES],
                symbols=symbols,
                callbacks={TRADES: [trade_callback(writer, specs, venue.aliases)]},
            )
        )
        if venue.bbo_interval > 0:
            handler.add_feed(
                feed_class(
                    channels=[L1_BOOK],
                    symbols=symbols,
                    callbacks={
                        L1_BOOK: [bbo_callback(writer, specs, venue.aliases, venue.bbo_interval)]
                    },
                )
            )
        handler.add_feed(
            feed_class(
                channels=[L2_BOOK],
                symbols=symbols,
                max_depth=BOOK_DEPTH,
                callbacks={
                    L2_BOOK: ([book_callback(writer, specs, venue.aliases)] if books_on else [])
                    + [
                        liquidity_callback(
                            writer, specs, aliases=venue.aliases, deep_books=deep_books
                        ),
                    ]
                },
            )
        )
        enabled[name] = symbols
        summary = ", ".join(f"{venue.stored_symbol(s)} [{specs[s].native_unit}]" for s in symbols)
        print(f"[perps] {name}: {summary}")

    sys.stdout.flush()
    if not enabled:
        print(f"[perps] no venue is available; retrying in {RETRY_SLEEP_SECONDS}s")
        sys.stdout.flush()
        time.sleep(RETRY_SLEEP_SECONDS)
        writer.close()
        return
    if skipped and reprobe > 0:
        watch_skipped(skipped, reprobe)

    try:
        handler.run()
    finally:
        writer.close()


if __name__ == "__main__":
    main()
