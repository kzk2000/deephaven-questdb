"""A feed that fails (REST 5xx at start-up) is retried; the other feeds of the worker keep running."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.ingest import worker  # noqa: E402


class FakeFeed:
    def __init__(self, id, fail_times=0):
        self.id, self.fail_times, self.runs, self.ok = id, fail_times, 0, asyncio.Event()

    async def run(self, stop):
        self.runs += 1
        if self.runs <= self.fail_times:
            raise ConnectionError("503")
        self.ok.set()
        await stop.wait()


class FakeHandler:
    def __init__(self, feeds):
        self.feeds, self._stop_event = feeds, None

    async def run_async(self):
        self._stop_event = asyncio.Event()
        self.stop = self._stop_event
        async with asyncio.TaskGroup() as tg:
            for f in self.feeds:
                tg.create_task(self._run_feed(f))


def test_failing_feed_is_retried_and_the_others_keep_running(monkeypatch):
    monkeypatch.setattr(worker, "FEED_RETRY_MIN", 0.01)
    monkeypatch.setattr(worker, "FEED_RETRY_MAX", 0.02)
    good, bad = FakeFeed("KRAKEN"), FakeFeed("COINBASE", fail_times=3)
    handler = worker.retrying_feed_handler(FakeHandler)([bad, good])

    async def go():
        task = asyncio.create_task(handler.run_async())
        await asyncio.wait_for(asyncio.gather(good.ok.wait(), bad.ok.wait()), 5)
        assert (good.runs, bad.runs) == (1, 4)
        handler.stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(go())
