"""The shipped feeds.yaml parses and builds an ingest plan (a typo here would only show at
container start). No network, no QuestDB."""

import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.ingest.config import LEGACY_SCRIPTS, build_plan, load  # noqa: E402


class FeedsYaml(unittest.TestCase):
    def test_plan_builds(self):
        cfg = load(os.path.join(ROOT, "feeds.yaml"))
        plan = build_plan(cfg, cpu_count=4)
        self.assertTrue(plan.workers or plan.legacy)
        shards = [s for w in plan.workers for s in w]
        self.assertTrue(shards)
        for s in shards:
            self.assertTrue(s.symbols, s.name)
            self.assertIn(s.channel, ("trades", "quotes", "books"))
        for name in plan.legacy:
            self.assertIn(name, LEGACY_SCRIPTS)
            self.assertTrue(os.path.exists(os.path.join(ROOT, LEGACY_SCRIPTS[name])), name)
        self.assertIn(plan.settings["books_writer"], ("shared", "per_worker"))


class OrderbooksSwitch(unittest.TestCase):
    def test_ingest_orderbooks_off_drops_only_the_books_channel(self):
        from src.ingest.config import orderbooks_enabled

        cfg = load(os.path.join(ROOT, "feeds.yaml"))

        def channels(env):
            plan = build_plan(cfg, cpu_count=4, env=env)
            return {s.channel for w in plan.workers for s in w}

        on, off = channels({}), channels({"INGEST_ORDERBOOKS": "0"})
        self.assertIn("books", on)
        self.assertNotIn("books", off)
        self.assertEqual(off, on - {"books"})
        self.assertFalse(orderbooks_enabled({"INGEST_ORDERBOOKS": "off"}))
        self.assertTrue(orderbooks_enabled({}))


if __name__ == "__main__":
    unittest.main()
