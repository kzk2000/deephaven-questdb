"""
The one Python reader of the ingest configuration: `config/feeds.yaml` (what is ingested) and
`config/exchanges/<name>.yaml` (how each exchange works). Used by every notebook, dashboard and
by scripts/health_check.py; the Rust ingest reads the same files and is tested against the same
examples (config/testdata/).

    from feeds_config import load
    cfg = load()                        # cached; re-reads when a file changes
    cfg.spot_symbols()                  # ['BTC-USD', 'ETH-USD', ...] in file order
    cfg.exchange("OKX").display_name    # 'OKX'

Needs PyYAML and nothing from Deephaven. The directory comes from the environment variable
FEEDS_CONFIG_DIR (default /config: the folder is mounted read-only into the containers).
Every error names the file and the key: `feeds.yaml: venues[2].symbols[1]: duplicate symbol`.
All errors of a load are reported together in one ConfigError.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

ENV_DIR = "FEEDS_CONFIG_DIR"
DEFAULT_DIR = "/config"

DASHBOARDS = ("crossarb", "perps", "spot")  # values of a symbol's `dashboards`
CONTRACTS = ("spot", "linear", "inverse")
UNITS = ("BASE", "USD", "CONTRACTS")
CHANNELS = ("trades", "bbo", "books", "liquidity")
TABLES = ("trades", "orderbooks", "bbo", "perps_liquidity")
FROM_INSTRUMENTS = "from_instruments"  # contract_size read from the venue's instrument list
DEFAULT_STALE_AFTER_S = 15.0  # dashboards: seconds without a row before an exchange is STALE
FALLBACK_FEE_BPS = 2.0  # an exchange without fees_bps


class ConfigError(ValueError):
    """Invalid configuration; `errors` lists every problem as 'file: key: message'."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


# =============================================================================
# Result types
# =============================================================================


@dataclass(frozen=True)
class Rule:
    """One symbol rule of an exchange file: stored name -> native name, contract facts."""

    match: str
    native: str
    quote: str
    contract: str
    unit: str
    contract_size: float | str = 1.0
    native_case: str = ""  # "" | "lower" | "upper"


@dataclass(frozen=True)
class Instrument:
    exchange: str
    symbol: str  # stored name
    base: str
    quote: str
    contract: str  # spot | linear | inverse
    unit: str  # BASE | USD | CONTRACTS
    native: str
    contract_size: float | str
    dashboards: tuple = ()  # empty = every dashboard

    @property
    def is_perp(self) -> bool:
        return self.contract != "spot"

    def in_dashboard(self, name: str) -> bool:
        return not self.dashboards or name in self.dashboards


@dataclass(frozen=True)
class Exchange:
    name: str  # stored name, e.g. BINANCE_FUTURES
    display_name: str
    color: str
    color_alt: str
    docs: str
    channels: tuple
    endpoints: dict
    max_symbols_per_connection: int
    rules: tuple
    levels: int | None
    whole_book: bool
    book_note: str
    stale_after_s: float
    no_data_note: str
    max_age_s: dict  # table -> seconds, only the tables this exchange overrides
    fees_bps: dict  # preset name -> taker bps
    raw: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def is_spot(self) -> bool:
        return all(r.contract == "spot" for r in self.rules)

    def linear_quote(self) -> str | None:
        """The quote of the first linear rule: the contract that cross-exchange comparisons use."""
        for rule in self.rules:
            if rule.contract == "linear":
                return rule.quote
        return None


@dataclass(frozen=True)
class Books:
    symbols: tuple
    depth: int
    interval_ms: int


@dataclass(frozen=True)
class Venue:
    exchange: Exchange
    instruments: tuple
    trades: bool
    bbo_conflate_ms: int | None  # None = no bbo channel
    books: Books | None
    liquidity: bool
    max_symbols_per_connection: int

    @property
    def name(self) -> str:
        return self.exchange.name


@dataclass(frozen=True)
class FeedsConfig:
    directory: str
    venues: tuple
    stats_seconds: int
    max_age_s: dict  # default freshness limit per table

    # ---- lookups -------------------------------------------------------------------------

    def venue(self, name: str) -> Venue | None:
        return next((v for v in self.venues if v.name == name), None)

    def exchange(self, name: str) -> Exchange | None:
        v = self.venue(name)
        return v.exchange if v else None

    def exchange_names(self, kind: str | None = None) -> list:
        """Configured exchanges in file order; kind 'spot' or 'perp' filters."""
        return [v.name for v in self.venues if _kind_ok(v.exchange, kind)]

    def label(self, exchange: str) -> str:
        """Display name of an `exchange` column value; an unknown exchange: Title Case."""
        ex = self.exchange(exchange)
        return ex.display_name if ex else str(exchange).replace("_", " ").title()

    def instruments(self, kind: str | None = None, dashboard: str | None = None) -> list:
        """Configured instruments; kind 'spot' | 'perp', dashboard = its selection tag."""
        out = []
        for v in self.venues:
            if not _kind_ok(v.exchange, kind):
                continue
            out += [i for i in v.instruments if dashboard is None or i.in_dashboard(dashboard)]
        return out

    # ---- selection rules -----------------------------------------------------------------

    def spot_exchanges(self, with_trades: bool = True) -> list:
        """Spot exchanges (every symbol rule is spot), in file order."""
        return [v.name for v in self.venues if v.exchange.is_spot and (v.trades or not with_trades)]

    def spot_symbols(self, dashboard: str | None = "spot") -> list:
        """Stored spot symbols of the spot exchanges, first appearance order, no duplicates."""
        seen = []
        for i in self.instruments("spot", dashboard):
            if i.symbol not in seen:
                seen.append(i.symbol)
        return seen

    def perp_assets(self, dashboard: str | None, min_venues: int = 2) -> list:
        """Bases of the perps tagged for `dashboard` that at least `min_venues` exchanges list,
        in first appearance order."""
        venues_of: dict = {}
        for i in self.instruments("perp", dashboard):
            venues_of.setdefault(i.base, set()).add(i.exchange)
        return [b for b, ex in venues_of.items() if len(ex) >= min_venues]

    def linear_perp_per_exchange(self, dashboard: str | None = "crossarb") -> list:
        """One linear contract per exchange and base: the exchange's first linear quote
        (Bybit: USDT, Deribit: USDC). Inverse contracts and other quotes are left out."""
        out = []
        for v in self.venues:
            quote = v.exchange.linear_quote()
            if quote is None:
                continue
            out += [
                i
                for i in v.instruments
                if i.is_perp
                and i.contract == "linear"
                and i.quote == quote
                and i.in_dashboard(dashboard)
            ]
        return out

    # ---- health --------------------------------------------------------------------------

    def tables(self, venue: Venue) -> list:
        """Tables that must receive rows from this venue."""
        out = []
        if venue.trades:
            out.append("trades")
        if venue.bbo_conflate_ms is not None:
            out.append("bbo")
        if venue.books:
            out.append("orderbooks")
        if venue.liquidity:
            out.append("perps_liquidity")
        return out

    def freshness_limits(self) -> dict:
        """{(table, exchange): max age in seconds} for every table that must be flowing."""
        limits = {}
        for v in self.venues:
            for table in self.tables(v):
                limits[(table, v.name)] = v.exchange.max_age_s.get(table, self.max_age_s[table])
        return limits


def _kind_ok(exchange: Exchange, kind: str | None) -> bool:
    if kind is None:
        return True
    if kind not in ("spot", "perp"):
        raise ValueError(f"kind must be 'spot' or 'perp', not {kind!r}")
    return exchange.is_spot == (kind == "spot")


# =============================================================================
# Loading and validation
# =============================================================================

_cache: dict = {}


def config_dir(path=None) -> Path:
    return Path(path or os.environ.get(ENV_DIR) or DEFAULT_DIR)


def load(path=None, exchanges=None) -> FeedsConfig:
    """The configuration of `path` (default: $FEEDS_CONFIG_DIR or /config); the exchange files
    are `exchanges` (default: <path>/exchanges). Cached per directory; a changed, added or
    removed file loads again."""
    directory = config_dir(path)
    xdir = Path(exchanges) if exchanges else directory / "exchanges"
    files = sorted(xdir.glob("*.yaml")) + [directory / "feeds.yaml"]
    stamp = tuple((str(f), f.stat().st_mtime_ns if f.exists() else None) for f in files)
    key = f"{directory}|{xdir}"
    hit = _cache.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    cfg = _build(directory, xdir)
    _cache[key] = (stamp, cfg)
    return cfg


def clear_cache() -> None:
    _cache.clear()


def _read_yaml(path: Path, name: str, errors: list):
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise ImportError("feeds_config needs PyYAML (pip install pyyaml)") from exc

    class Strict(yaml.SafeLoader):
        """SafeLoader that rejects a key written twice in one mapping."""

    def mapping(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        data = yaml.load(path.read_text(), Loader=Strict)  # noqa: S506 (a SafeLoader)
    except OSError as exc:
        errors.append(f"{name}: cannot read the file ({exc.strerror or exc})")
        return None
    except yaml.YAMLError as exc:
        errors.append(f"{name}: invalid YAML: {str(exc).splitlines()[0]}")
        return None
    if not isinstance(data, dict):
        errors.append(f"{name}: the file must be a mapping")
        return None
    return data


class _Checker:
    """Typed access to one mapping; every problem is appended to `errors` as
    'file: key.path: message'. Unknown keys are errors (`finish`)."""

    def __init__(self, data, where: str, errors: list, prefix: str = ""):
        self.data, self.where, self.errors, self.prefix = data, where, errors, prefix
        self.used: set = set()

    def err(self, key, msg):
        path = f"{self.prefix}{key}" if key else self.prefix.rstrip(".")
        self.errors.append(f"{self.where}: {path}: {msg}" if path else f"{self.where}: {msg}")

    def get(self, key, types, default=None, required=False, label=""):
        self.used.add(key)
        if key not in self.data:
            if required:
                self.err(key, "missing")
            return default
        value = self.data[key]
        types = types if isinstance(types, tuple) else (types,)
        if isinstance(value, bool) and bool not in types:
            ok = False
        else:
            ok = isinstance(value, types)
        if not ok:
            names = label or "/".join(t.__name__ for t in types)
            self.err(key, f"expected {names}, got {type(value).__name__} ({value!r})")
            return default
        return value

    def number(self, key, default=None, required=False, minimum=0, strict=True):
        """int or float > minimum (>= minimum when not strict)."""
        v = self.get(key, (int, float), default, required, "a number")
        if v is not default and (v <= minimum if strict else v < minimum):
            self.err(key, f"must be {'>' if strict else '>='} {minimum}, got {v!r}")
            return default
        return v

    def integer(self, key, default=None, minimum=0, required=False):
        """A whole number >= minimum (20.0 counts, 20.5 does not)."""
        v = self.get(key, (int, float), default, required, "an integer")
        if isinstance(v, float):
            if not v.is_integer():
                self.err(key, f"expected an integer, got float ({v!r})")
                return default
            v = int(v)
        if v is not default and v < minimum:
            self.err(key, f"must be >= {minimum}, got {v!r}")
            return default
        return v

    def integers(self, key, maximum):
        """A list of whole numbers from 1 to maximum."""
        for n, item in enumerate(self.get(key, list, None, label="a list") or ()):
            if isinstance(item, bool) or not isinstance(item, int):
                self.err(
                    f"{key}[{n}]", f"expected an integer, got {type(item).__name__} ({item!r})"
                )
            elif not 1 <= item <= maximum:
                self.err(f"{key}[{n}]", f"must be 1..={maximum}, got {item}")

    def strings(self, key, allowed=None, required=False):
        v = self.get(key, list, None, required, "a list")
        out = []
        for n, item in enumerate(v or ()):
            if not isinstance(item, str):
                self.err(f"{key}[{n}]", f"expected a string, got {type(item).__name__} ({item!r})")
            elif allowed is not None and item not in allowed:
                self.err(f"{key}[{n}]", f"{item!r} is not one of {', '.join(allowed)}")
            else:
                out.append(item)
        return tuple(out)

    def sub(self, key, required=False):
        """A nested mapping and the checker of it."""
        data = self.get(key, dict, {}, required)
        return _Checker(data, self.where, self.errors, f"{self.prefix}{key}.")

    def finish(self):
        for key in self.data:
            if key not in self.used:
                self.err(str(key), "unknown key")


_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _rule(raw, c: _Checker, n: int) -> Rule | None:
    if not isinstance(raw, dict):
        c.err(f"symbols[{n}]", f"expected a mapping, got {type(raw).__name__}")
        return None
    r = _Checker(raw, c.where, c.errors, f"{c.prefix}symbols[{n}].")
    match = r.get("match", str, required=True)
    native = r.get("native", str, required=True)
    quote = r.get("quote", str, required=True)
    contract = r.get("contract", str, required=True)
    unit = r.get("unit", str, required=True)
    size = r.get("contract_size", (int, float, str), 1.0, label="a number or from_instruments")
    case = r.get("native_case", str, "")
    r.finish()
    for key, value, allowed in (
        ("contract", contract, CONTRACTS),
        ("unit", unit, UNITS),
        ("native_case", case, ("", "lower", "upper")),
    ):
        if value is not None and value not in allowed:
            r.err(key, f"{value!r} is not one of {', '.join(a for a in allowed if a)}")
            return None
    if isinstance(size, str) and size != FROM_INSTRUMENTS:
        r.err("contract_size", f"{size!r} must be a number or {FROM_INSTRUMENTS}")
        return None
    if not isinstance(size, str) and size <= 0:
        r.err("contract_size", f"must be > 0, got {size!r}")
        return None
    if None in (match, native, quote, contract, unit):
        return None
    for key, text in (("match", match), ("native", native)):
        bad = sorted(set(_PLACEHOLDER.findall(text)) - {"base", "quote"})
        if bad:
            r.err(key, f"unknown placeholder {{{bad[0]}}} (only {{base}} and {{quote}})")
            return None
    if "{base}" not in match:
        r.err("match", "must contain {base}")
        return None
    return Rule(match, native, quote, contract, unit, size, case)


def _exchange(path: Path, errors: list) -> Exchange | None:
    where = f"exchanges/{path.name}"
    data = _read_yaml(path, where, errors)
    if data is None:
        return None
    n0 = len(errors)
    c = _Checker(data, where, errors)
    name = c.get("exchange", str, required=True)
    display = c.get("display_name", str, required=True)
    color = c.get("color", str, required=True)
    color_alt = c.get("color_alt", str, color)
    docs = c.get("docs", str, required=True)
    channels = c.strings("channels", CHANNELS, required=True)

    cc = c.sub("connection", required=True)
    endpoints = cc.get("endpoints", dict, {}, required=True)
    if not endpoints and "endpoints" in cc.data:
        cc.err("endpoints", "at least one endpoint")
    for key, url in endpoints.items():
        if not (isinstance(url, str) and url.startswith(("wss://", "ws://"))):
            cc.err(f"endpoints.{key}", "expected a ws:// or wss:// URL")
    per_conn = cc.integer("max_symbols_per_connection", minimum=1, required=True)
    for key in (
        "messages_per_second",
        "messages_per_minute",
        "subscribes_per_hour",
        "ping_interval_s",
        "heartbeat_interval_s",
    ):
        cc.number(key)
    cc.number("silence_timeout_s", required=True)
    cc.finish()

    ic = c.sub("instruments")
    ic.get("url", str, required=bool(ic.data))
    ic.finish()

    rules = []
    raw_rules = c.get("symbols", list, [], required=True, label="a list")
    if "symbols" in data and not raw_rules:
        c.err("symbols", "at least one rule")
    for n, raw in enumerate(raw_rules):
        rule = _rule(raw, c, n)
        if rule:
            rules.append(rule)
    keys = [r.match.replace("{quote}", r.quote) for r in rules]
    for key in sorted({k for k in keys if keys.count(k) > 1}):
        c.err("symbols", f"two rules match {key!r}")

    bc = c.sub("books")
    levels = bc.integer("levels", minimum=1)
    whole = bc.get("whole_book", bool, False)
    note = bc.get("note", str, "")
    bc.integers("depths", 2**32 - 1)
    bc.integers("aggregated_sig_figs", 255)
    bc.finish()

    dc = c.sub("dashboard")
    stale = dc.number("stale_after_s", DEFAULT_STALE_AFTER_S)
    no_data = dc.get("no_data_note", str, "")
    dc.finish()

    hc = c.sub("health")
    ac = hc.sub("max_age_s")
    ages = {}
    for table in TABLES:
        v = ac.number(table)
        if v is not None:
            ages[table] = float(v)
    ac.finish()
    hc.finish()

    fc = c.sub("fees_bps")
    fees = {k: float(fc.number(k, 0.0, minimum=0, strict=False)) for k in list(fc.data)}
    fc.used.update(fc.data)
    fc.finish()
    c.finish()

    if name is not None and name != path.stem.upper():
        c.err("exchange", f"{name!r} does not match the file name {path.name}")
    if len(errors) > n0 or None in (name, display, color, docs, per_conn):
        return None
    return Exchange(
        name=name,
        display_name=display,
        color=color,
        color_alt=color_alt,
        docs=docs,
        channels=channels,
        endpoints=dict(endpoints),
        max_symbols_per_connection=per_conn,
        rules=tuple(rules),
        levels=levels,
        whole_book=whole,
        book_note=note,
        stale_after_s=float(stale),
        no_data_note=no_data,
        max_age_s=ages,
        fees_bps=fees,
        raw=data,
    )


def _instrument(ex: Exchange, entry, c: _Checker, k: int) -> Instrument | None:
    key = f"symbols[{k}]"
    if isinstance(entry, str):
        entry = {"symbol": entry}
    if not isinstance(entry, dict):
        c.err(key, f"expected a symbol or a mapping, got {type(entry).__name__}")
        return None
    s = _Checker(entry, c.where, c.errors, f"{c.prefix}{key}.")
    symbol = s.get("symbol", str, required=True)
    native = s.get("native", str)
    size = s.number("contract_size")
    dashboards = s.strings("dashboards", DASHBOARDS)
    s.finish()
    if symbol is None:
        return None
    for rule in ex.rules:
        text = re.escape(rule.match.replace("{quote}", rule.quote))
        m = re.fullmatch(text.replace(re.escape("{base}"), "(?P<base>[A-Z0-9]+)"), symbol)
        if not m:
            continue
        base = m.group("base")
        nat = native or rule.native.format(base=base, quote=rule.quote)
        if not native and rule.native_case:
            nat = nat.lower() if rule.native_case == "lower" else nat.upper()
        return Instrument(
            ex.name,
            symbol,
            base,
            rule.quote,
            rule.contract,
            rule.unit,
            nat,
            size if size is not None else rule.contract_size,
            dashboards,
        )
    c.err(key, f"symbol {symbol!r} matches no symbol rule of exchanges/{ex.name.lower()}.yaml")
    return None


def _venue(raw, n: int, exchanges: dict, defaults: dict, errors: list) -> Venue | None:
    if not isinstance(raw, dict):
        errors.append(f"feeds.yaml: venues[{n}]: expected a mapping, got {type(raw).__name__}")
        return None
    c = _Checker(raw, "feeds.yaml", errors, f"venues[{n}].")
    name = c.get("exchange", str, required=True)
    ex = exchanges.get(name) if name else None
    if name and ex is None:
        c.err("exchange", f"unknown exchange {name!r} (no exchanges/{name.lower()}.yaml)")
    symbols_raw = c.get("symbols", list, [], required=True, label="a list")
    trades = c.get("trades", bool, False)
    bbo_raw = c.get("bbo", (bool, dict), False, label="true, false or {conflate_ms: N}")
    books_raw = c.get("books", (bool, dict), False, label="true, false or a mapping")
    liquidity = c.get("liquidity", bool, False)
    per_conn = c.integer("max_symbols_per_connection", minimum=1)
    c.finish()
    if ex is None:
        return None
    if "symbols" in raw and not symbols_raw:
        c.err("symbols", "at least one symbol")
    instruments, seen = [], set()
    for k, entry in enumerate(symbols_raw):
        inst = _instrument(ex, entry, c, k)
        if inst is None:
            continue
        if inst.symbol in seen:
            c.err(f"symbols[{k}]", f"duplicate symbol {inst.symbol!r}")
            continue
        seen.add(inst.symbol)
        instruments.append(inst)
    for on, channel in (
        (trades, "trades"),
        (liquidity, "liquidity"),
        (bbo_raw is not False, "bbo"),
        (books_raw is not False, "books"),
    ):
        if on and channel not in ex.channels:
            c.err(channel, f"{ex.name} has no {channel} channel")
    if liquidity and any(not i.is_perp for i in instruments):
        c.err("liquidity", "only perpetual contracts have liquidity rows")

    bbo = None
    if bbo_raw is not False:  # an empty mapping switches it on with the defaults
        b = _Checker({} if bbo_raw is True else bbo_raw, "feeds.yaml", errors, f"venues[{n}].bbo.")
        bbo = b.integer("conflate_ms", (defaults.get("bbo") or {}).get("conflate_ms", 0))
        b.finish()
    books = None
    if books_raw is not False:
        b = _Checker(
            {} if books_raw is True else books_raw, "feeds.yaml", errors, f"venues[{n}].books."
        )
        dbooks = defaults.get("books") or {}
        depth = b.integer("depth", dbooks.get("depth", 20), minimum=1)
        interval = b.integer("interval_ms", dbooks.get("interval_ms", 50))
        subset = b.strings("symbols")
        b.finish()
        for k, s in enumerate(subset):
            if s not in seen:
                b.err(f"symbols[{k}]", f"{s!r} is not in symbols")
        if len(set(subset)) != len(subset):
            b.err("symbols", "duplicate symbol")
        books = Books(tuple(subset) or tuple(i.symbol for i in instruments), depth, interval)
    return Venue(
        ex,
        tuple(instruments),
        trades,
        bbo,
        books,
        liquidity,
        per_conn or ex.max_symbols_per_connection,
    )


def _build(directory: Path, xdir: Path) -> FeedsConfig:
    errors: list = []
    exchanges = {}
    for path in sorted(xdir.glob("*.yaml")):
        ex = _exchange(path, errors)
        if ex:
            exchanges[ex.name] = ex
    data = _read_yaml(directory / "feeds.yaml", "feeds.yaml", errors)
    if data is None:
        raise ConfigError(errors)
    c = _Checker(data, "feeds.yaml", errors)
    dc = c.sub("defaults")
    for key, fields in (("books", ("depth", "interval_ms")), ("bbo", ("conflate_ms",))):
        sc = dc.sub(key)
        for f in fields:
            sc.integer(f, minimum=1 if f == "depth" else 0)
        sc.finish()
    stats = dc.number("stats_seconds", 10)
    hc = dc.sub("health")
    ac = hc.sub("max_age_s")
    ages = {}
    for table in TABLES:
        v = ac.number(table, required=True)
        if v is not None:
            ages[table] = float(v)
    ac.finish()
    hc.finish()
    dc.finish()
    raw_venues = c.get("venues", list, [], required=True, label="a list")
    c.finish()
    venues, names = [], set()
    for n, raw in enumerate(raw_venues):
        venue = _venue(raw, n, exchanges, data.get("defaults") or {}, errors)
        if venue is None:
            continue
        if venue.name in names:
            errors.append(f"feeds.yaml: venues[{n}].exchange: duplicate exchange {venue.name!r}")
            continue
        names.add(venue.name)
        venues.append(venue)
    if errors:
        raise ConfigError(errors)
    return FeedsConfig(str(directory), tuple(venues), stats, ages)
