"""One ingest worker process: its shards of the plan on one event loop (uvloop), one QuestDB
sender (QWP), conflation and stats. Started by the supervisor:

    python -m src.ingest.worker --plan /tmp/ingest-plan.json --worker 3
"""

import argparse
import asyncio
import importlib
import os
import socket
import sys

from src.ingest.config import Plan
from src.ingest.handlers import BboHandler, BookConflator, TradeHandler
from src.ingest.stats import Stats
from src.ingest.writer_channel import route_rows


def resolve_exchange(name):
    """cryptofeed exchange id (COINBASE) or "module:Class" (e.g. src.binance_ws:BinanceFuturesWS)."""
    if ":" in name:
        module, cls = name.split(":", 1)
        return getattr(importlib.import_module(module), cls)
    from cryptofeed.exchanges import EXCHANGE_MAP

    try:
        return EXCHANGE_MAP[name.upper()]
    except KeyError:
        raise ValueError(f"unknown exchange {name!r}") from None


def bbo_channel(cls):
    """L1_BOOK (bid/ask with sizes) where the venue has it, else TICKER."""
    from cryptofeed.defines import L1_BOOK, TICKER

    chans = getattr(cls, "websocket_channels", {}) or {}
    return L1_BOOK if chans.get(L1_BOOK) else TICKER


def build_feeds(shards, writer, stats):
    """cryptofeed feed objects (one connection per shard) and the tickers to call periodically."""
    from cryptofeed.defines import L2_BOOK, TRADES

    feeds, tickers = [], []
    trade_handler = None
    for s in shards:
        cls = resolve_exchange(s.exchange)
        opts = dict(s.options)
        if s.channel == "trades":
            trade_handler = trade_handler or TradeHandler(writer, stats)
            ch, cb = TRADES, trade_handler
        elif s.channel == "bbo":
            h = BboHandler(writer, stats, conflate_ms=s.params.get("conflate_ms", 0))
            if h.interval:
                tickers.append(h.tick)
            ch, cb = bbo_channel(cls), h
        elif s.channel == "books":
            h = BookConflator(
                writer,
                stats,
                depth=s.params.get("depth", 20),
                interval_ms=s.params.get("interval_ms", 250),
            )
            tickers.append(h.tick)
            ch, cb = L2_BOOK, h
        else:
            raise ValueError(f"unknown channel {s.channel}")
        feeds.append(cls(symbols=s.symbols, channels=[ch], callbacks={ch: cb}, **opts))
    return feeds, tickers


FEED_RETRY_MIN, FEED_RETRY_MAX = 5.0, 60.0


def retrying_feed_handler(base):
    """`base` (cryptofeed's FeedHandler) with one change: a feed that raises (typically its
    start-up REST call for symbols answering 5xx) is retried after a growing pause instead of
    ending the whole run, which would take the other feeds of this worker down with it."""
    import logging

    log = logging.getLogger("ingest.worker")

    class RetryingFeedHandler(base):
        async def _run_feed(self, feed):
            delay = FEED_RETRY_MIN
            while not self._stop_event.is_set():
                started = asyncio.get_running_loop().time()
                try:
                    return await feed.run(self._stop_event)
                except Exception as e:
                    if asyncio.get_running_loop().time() - started > 120:
                        delay = FEED_RETRY_MIN  # it ran for a while: a fresh failure
                    log.error("feed %s failed (%r); retrying in %.0fs", feed.id, e, delay)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), delay)
                except TimeoutError:
                    pass
                delay = min(FEED_RETRY_MAX, delay * 2)

    return RetryingFeedHandler


async def amain(plan, index):
    from cryptofeed import FeedHandler

    from src.questdb_writer import QuestDBWriter

    shards = plan.workers[index]
    name = f"{os.environ.get('INGEST_NAME') or socket.gethostname()}-w{index}"
    writer = QuestDBWriter(
        auto_flush_interval_ms=plan.settings.get("flush_ms"),
        sender_id=f"ingest-w{index}",
    )
    writer = route_rows(writer, label=f"w{index}")  # trades + orderbooks + bbo -> shared writer
    venues = ",".join(sorted({s.name for s in shards}))
    nsym = sum(len(s.symbols) for s in shards)
    stats = Stats(name, venues, nsym, writer, interval=plan.settings.get("stats_seconds", 10))
    feeds, tickers = build_feeds(shards, writer, stats)
    fh = retrying_feed_handler(FeedHandler)(
        config={"uvloop": True, "log": {"filename": "", "level": "WARNING"}}
    )
    for f in feeds:
        fh.add_feed(f)
    print(f"[{name}] {len(feeds)} connections, {nsym} symbol subscriptions: {venues}", flush=True)
    bg = [asyncio.create_task(stats.loop_lag()), asyncio.create_task(stats.run(tickers))]
    try:
        await fh.run_async(install_signal_handlers=True)
    finally:
        for t in bg:
            t.cancel()
        for t in tickers:  # last conflated states
            t(now=float("inf"))
        writer.close()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=True)
    ap.add_argument("--worker", type=int, required=True)
    a = ap.parse_args(argv)
    with open(a.plan) as f:
        plan = Plan.from_json(f.read())
    if not 0 <= a.worker < len(plan.workers):
        sys.exit(f"worker {a.worker} not in plan ({len(plan.workers)} workers)")
    try:
        import uvloop

        factory = uvloop.new_event_loop
    except ImportError:
        factory = None
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(amain(plan, a.worker))


if __name__ == "__main__":
    main()
