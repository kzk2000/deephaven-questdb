"""Worker health: message and row rates, exchange-to-receipt delay, event-loop lag, memory.

Every `interval` seconds one row per channel goes to the ingest_stats table (and one log line).
A rising loop lag means the worker cannot keep up: give it fewer symbols (more workers, or a
smaller max_symbols_per_connection), see feeds.yaml.
"""

import asyncio
import os
import random
import time

_RESERVOIR = 2048


def _pct(sorted_vals, p):
    if not sorted_vals:
        return None
    i = min(len(sorted_vals) - 1, max(0, int(round(p / 100.0 * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


class ChannelStats:
    __slots__ = ("msgs", "rows", "skipped", "_delays", "_seen", "_last_msgs", "_last_rows")

    def __init__(self):
        self.msgs = self.rows = self.skipped = 0
        self._delays = []
        self._seen = 0
        self._last_msgs = self._last_rows = 0

    def delay(self, seconds):
        """exchange timestamp -> receipt, reservoir-sampled per interval"""
        self._seen += 1
        d = self._delays
        if len(d) < _RESERVOIR:
            d.append(seconds)
        else:
            j = random.randrange(self._seen)
            if j < _RESERVOIR:
                d[j] = seconds

    def take(self, dt):
        d = sorted(self._delays)
        self._delays = []
        self._seen = 0
        out = {
            "msgs": self.msgs,
            "rows": self.rows,
            "skipped": self.skipped,
            "msgs_per_s": (self.msgs - self._last_msgs) / dt if dt > 0 else 0.0,
            "rows_per_s": (self.rows - self._last_rows) / dt if dt > 0 else 0.0,
            "delay_p50_ms": None if not d else _pct(d, 50) * 1000,
            "delay_p99_ms": None if not d else _pct(d, 99) * 1000,
        }
        self._last_msgs, self._last_rows = self.msgs, self.rows
        return out


class Stats:
    def __init__(self, worker, venues, symbols, writer, interval=10.0):
        self.worker, self.venues, self.symbols = worker, venues, symbols
        self.writer, self.interval = writer, interval
        self.channels = {}
        self._lags = []

    def channel(self, name):
        if name not in self.channels:
            self.channels[name] = ChannelStats()
        return self.channels[name]

    async def loop_lag(self, period=0.1):
        """How late the event loop wakes up: queued work it has not got to yet."""
        loop = asyncio.get_running_loop()
        while True:
            t0 = loop.time()
            await asyncio.sleep(period)
            self._lags.append(max(0.0, loop.time() - t0 - period))

    @staticmethod
    def rss_mb():
        try:
            with open("/proc/self/statm") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
        except (OSError, ValueError, IndexError):
            return None

    def report(self, dt):
        lags = sorted(self._lags)
        self._lags = []
        lag_p99 = None if not lags else _pct(lags, 99) * 1000
        lag_max = None if not lags else lags[-1] * 1000
        rss = self.rss_mb()
        rejections = getattr(self.writer, "rejections", None)
        books = getattr(self.writer, "books_client", None)  # set when books are routed
        dropped = None if books is None else books.dropped
        resent = None if books is None else books.resent
        now = time.time()
        line = [f"[{self.worker}]"]
        for name, ch in self.channels.items():
            s = ch.take(dt)
            self.writer.write_row(
                "ingest_stats",
                symbols={"worker": self.worker, "channel": name},
                columns={
                    "venues": self.venues,
                    "symbols": self.symbols,
                    **s,
                    "loop_lag_p99_ms": lag_p99,
                    "loop_lag_max_ms": lag_max,
                    "rejections": rejections,
                    "discarded": dropped,
                    "resent": resent,
                    "rss_mb": rss,
                },
                timestamp=now,
            )
            line.append(f"{name} {s['msgs_per_s']:.0f} msg/s -> {s['rows_per_s']:.0f} rows/s")
        line.append(f"loop lag p99 {lag_p99 or 0:.1f} ms")
        print("  ".join(line), flush=True)

    async def run(self, tickers=()):
        """Report every interval; call each ticker (conflation flush) every 50 ms meanwhile."""
        loop = asyncio.get_running_loop()
        last = loop.time()
        while True:
            await asyncio.sleep(0.05)
            for t in tickers:
                t()
            now = loop.time()
            if now - last >= self.interval:
                try:
                    self.report(now - last)
                except Exception as e:  # stats must never stop ingestion
                    print(f"[{self.worker}] stats failed: {e}", flush=True)
                last = now
