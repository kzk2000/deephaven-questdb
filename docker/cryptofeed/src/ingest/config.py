"""feeds.yaml -> a plan: which worker process subscribes to what.

    defaults:                       # all optional
      workers: auto                 # processes for the sharded feeds; auto = CPUs - 1 (min 1)
      books_writer: shared          # orderbooks + bbo rows through ONE writer process, or per_worker
      max_symbols_per_connection: 100
      quotes:  {conflate_ms: 0}     # 0 = every change (unchanged quotes are always skipped)
      books:   {depth: 20, interval_ms: 250}
    venues:
      - exchange: COINBASE          # cryptofeed exchange id, or "module:Class" for a subclass
        symbols: [BTC-USD, ETH-USD]
        trades: true
        quotes: true                # or {conflate_ms: 100, symbols: [...]}
        books: {symbols: [BTC-USD], depth: 20, interval_ms: 100, options: {max_depth: 2000}}
        options: {}                 # keyword arguments for the feed class (every channel)
        max_symbols_per_connection: 50
    legacy: [perps]                 # src/script/cryptofeed_3_perps.py, supervised as-is

Channels: trades -> trades table, quotes -> bbo table (top of book), books -> orderbooks table.
A shard is one (venue, channel, symbol chunk): one websocket connection. Shards are packed onto
workers by estimated message rate (`weight` per symbol: trades 1, quotes 4, books 6 by default;
override per venue channel with `weight:`), heaviest first onto the least loaded worker.
"""

import json
import os
from dataclasses import asdict, dataclass, field

CHANNELS = ("trades", "quotes", "books")
BOOKS_WRITER_MODES = ("shared", "per_worker")
FLUSH_MODES = ("adaptive", "interval")
DEFAULT_WEIGHT = {"trades": 1.0, "quotes": 4.0, "books": 6.0}
LEGACY_SCRIPTS = {
    "perps": "src/script/cryptofeed_3_perps.py",
    "trades": "src/script/cryptofeed_1_trades.py",
    "orderbooks": "src/script/cryptofeed_2_orderbooks.py",
}


@dataclass
class Shard:
    exchange: str  # cryptofeed id (COINBASE) or "module:Class"
    channel: str  # trades | quotes | books
    symbols: list
    options: dict = field(default_factory=dict)  # feed class kwargs
    params: dict = field(default_factory=dict)  # channel params (conflate_ms, depth, interval_ms)
    weight: float = 1.0

    @property
    def name(self):
        return f"{self.exchange.split(':')[-1].lower()}/{self.channel}"


@dataclass
class Plan:
    workers: list  # list of lists of Shard
    legacy: list  # names from LEGACY_SCRIPTS
    settings: dict

    def to_json(self):
        return json.dumps(
            {
                "workers": [[asdict(s) for s in w] for w in self.workers],
                "legacy": self.legacy,
                "settings": self.settings,
            }
        )

    @staticmethod
    def from_json(text):
        d = json.loads(text)
        return Plan([[Shard(**s) for s in w] for w in d["workers"]], d["legacy"], d["settings"])

    def summary(self):
        lines = []
        for i, w in enumerate(self.workers):
            load = sum(s.weight for s in w)
            parts = ", ".join(f"{s.name}x{len(s.symbols)}" for s in w)
            lines.append(f"  worker {i}: load {load:.0f}  [{parts}]")
        if self.legacy:
            lines.append(f"  legacy: {', '.join(self.legacy)}")
        return "\n".join(lines)


def load(path):
    with open(path) as f:
        text = f.read()
    try:
        import yaml

        return yaml.safe_load(text) or {}
    except ImportError:  # cryptofeed depends on pyyaml; JSON config also works without it
        return json.loads(text)


def _channel_params(venue, channel, defaults):
    v = venue.get(channel)
    if not v:
        return None
    params = dict(defaults.get(channel) or {})
    if isinstance(v, dict):
        params.update(v)
    return params


def orderbooks_enabled(env=None):
    """False when INGEST_ORDERBOOKS is 0/false/no/off: no books channel, no orderbooks rows
    (spot workers and the perps feed; perps liquidity metrics are still computed)."""
    env = os.environ if env is None else env
    return str(env.get("INGEST_ORDERBOOKS", "1")).strip().lower() not in ("0", "false", "no", "off")


def build_plan(cfg, cpu_count=None, env=None):
    books_on = orderbooks_enabled(env)
    defaults = cfg.get("defaults") or {}
    max_per_conn = int(defaults.get("max_symbols_per_connection", 100))
    shards = []
    for venue in cfg.get("venues") or []:
        exchange = venue["exchange"]
        base_symbols = list(venue.get("symbols") or [])
        per_conn = int(venue.get("max_symbols_per_connection", max_per_conn))
        options = dict(venue.get("options") or {})
        for channel in CHANNELS:
            if channel == "books" and not books_on:
                continue
            params = _channel_params(venue, channel, defaults)
            if params is None:
                continue
            symbols = list(params.pop("symbols", None) or base_symbols)
            if not symbols:
                raise ValueError(f"{exchange} {channel}: no symbols")
            per_symbol = float(params.pop("weight", DEFAULT_WEIGHT[channel]))
            ch_options = {
                **options,
                **(params.pop("options", None) or {}),
            }  # e.g. books: {options: {max_depth: 2000}}
            ch_per_conn = int(params.pop("max_symbols_per_connection", per_conn))
            for i in range(0, len(symbols), ch_per_conn):
                chunk = symbols[i : i + ch_per_conn]
                shards.append(
                    Shard(exchange, channel, chunk, ch_options, params, per_symbol * len(chunk))
                )
    n = defaults.get("workers", "auto")
    if n in (None, "auto"):
        n = max(1, (cpu_count or os.cpu_count() or 2) - 1)
    n = max(1, min(int(n), len(shards))) if shards else 0
    workers = [[] for _ in range(n)]
    loads = [0.0] * n
    for s in sorted(shards, key=lambda s: -s.weight):  # LPT: heaviest first, least loaded worker
        i = loads.index(min(loads))
        workers[i].append(s)
        loads[i] += s.weight
    legacy = [x for x in (cfg.get("legacy") or []) if x]
    for x in legacy:
        if x not in LEGACY_SCRIPTS:
            raise ValueError(f"unknown legacy feed {x!r} (known: {', '.join(LEGACY_SCRIPTS)})")
    books_writer = str(defaults.get("books_writer", "shared")).lower()
    if books_writer not in BOOKS_WRITER_MODES:
        raise ValueError(f"books_writer must be one of {BOOKS_WRITER_MODES}, got {books_writer!r}")
    flush_mode = str(defaults.get("flush_mode", "adaptive")).lower()
    if flush_mode not in FLUSH_MODES:
        raise ValueError(f"flush_mode must be one of {FLUSH_MODES}, got {flush_mode!r}")
    settings = {
        "books_writer": books_writer,
        "flush_ms": int(defaults.get("flush_ms", 50)),
        "flush_mode": flush_mode,
        "stats_seconds": float(defaults.get("stats_seconds", 10)),
    }
    return Plan(workers, legacy, settings)
