"""
Pure-Python math for the cross-exchange arbitrage dashboard (crossarb_dashboard.py).

No Deephaven imports, so it is unit-tested server-free
(docker/cryptofeed/tests/unit/test_crossarb_lib.py).

Convention: buy at the best ask on venue A, sell at the best bid on venue B, same symbol.
    gross edge   (bid_B - ask_A) / ask_A * 1e4                                   [bps]
    net edge     (bid_B * (1 - fee_B) - ask_A * (1 + fee_A)) / (ask_A * (1 + fee_A)) * 1e4
                 taker fees on both legs, fee_X = fee_bps_X / 1e4; the fee on the buy is paid in
                 quote currency on top of the price, the fee on the sell comes off the proceeds
    size         min(ask size A, bid size B), base coin (orderbooks sizes are base coin)
    profit       size * (bid_B * (1 - fee_B) - ask_A * (1 + fee_A))                [USD]
    stale        either leg older than `stale_s` (age = now - receipt time of that book)
A stale pair is never an opportunity: venues update at very different rates and a quote that
has not changed for seconds says nothing about where that venue trades now.

The Deephaven formulas are built here as strings (`*_expr`) so the notebook and the tests use one
definition of the math: the same expressions are evaluated by `pair_metrics` in Python.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

import feeds_config

# =============================================================================
# Venues and fees (config/feeds.yaml + config/exchanges/*.yaml through feeds_config)
# =============================================================================
#
# Selection rule: the comparison covers one linear perpetual per exchange and base coin: the
# first linear symbol rule of the exchange file names its quote (Deribit and Hyperliquid: USDC,
# OKX, Binance and Bybit: USDT). Inverse contracts (different size / PnL units) and the other
# quotes of an exchange (Bybit's USDC perps) are left out. A base coin is compared when at least
# MIN_VENUES exchanges list it. USDC-vs-USDT pairs contain the USDT/USDC basis, which is not
# FX-adjusted. A venue that updates slowly (Hyperliquid) shows STALE cells when its quote is
# older than the guard.

DASHBOARD = "crossarb"  # the `dashboards` tag of a symbol
MIN_VENUES = 2
# Taker fee presets of the dashboard: label -> key of `fees_bps` in the exchange files. They are
# presets, not facts: the dashboard lets you edit every number.
#   retail: entry-tier taker schedule (rounded); pro: high-volume tier, roughly 1-2 bps;
#   zero: no fees, shows the raw (gross) edge
FEE_PRESET_KEYS = {"Retail": "retail", "Pro": "pro"}
ZERO_PRESET = "Zero"
DEFAULT_PRESET = "Pro"
FALLBACK_FEE_BPS = feeds_config.FALLBACK_FEE_BPS  # a venue that is not in the table


class Universe:
    """Everything derived from one configuration: labels, compared contracts, fees."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.venue_labels = {ex.name: ex.display_name for ex in (v.exchange for v in cfg.venues)}
        picked = cfg.linear_perp_per_exchange(DASHBOARD)
        exchanges_of: dict = {}
        for inst in picked:
            exchanges_of.setdefault(inst.base, set()).add(inst.exchange)
        self.underlyings = tuple(b for b, ex in exchanges_of.items() if len(ex) >= MIN_VENUES)
        self.instruments = [i for i in picked if i.base in self.underlyings]
        # exchange column value -> (quote currency, display label)
        self.linear_venues: dict = {}
        for inst in self.instruments:
            label = f"{self.venue_labels[inst.exchange]} ({inst.quote})"
            self.linear_venues[inst.exchange] = (inst.quote, label)
        self.perp_labels = tuple(label for _, label in self.linear_venues.values())
        self.label_quote = {label: quote for quote, label in self.linear_venues.values()}
        self.fees = {name: {} for name in (*FEE_PRESET_KEYS, ZERO_PRESET)}
        for ex in (v.exchange for v in cfg.venues):
            labels = [ex.display_name]
            if ex.name in self.linear_venues:
                labels.append(self.linear_venues[ex.name][1])
            for name, key in FEE_PRESET_KEYS.items():
                if key in ex.fees_bps:
                    for label in labels:
                        self.fees[name][label] = ex.fees_bps[key]


_universe: dict = {}


def universe(cfg=None) -> Universe:
    """The Universe of `cfg` (default: feeds_config.load()), built once per configuration."""
    cfg = cfg if cfg is not None else feeds_config.load()
    hit = _universe.get(id(cfg))
    if hit is None or hit.cfg is not cfg:
        _universe.clear()
        hit = _universe[id(cfg)] = Universe(cfg)
    return hit


def underlyings(cfg=None) -> tuple:
    return universe(cfg).underlyings


def perp_labels(cfg=None) -> tuple:
    """Display labels of the compared perps in display order ('Deribit (USDC)', ...)."""
    return universe(cfg).perp_labels


def fee_presets(cfg=None) -> dict:
    """{preset name: {venue label: taker bps}}; 'Zero' is empty (every fee 0)."""
    return universe(cfg).fees


def basis_label(cfg=None) -> str:
    """'USDC/USDT': the quotes of the compared contracts, when there is more than one."""
    quotes = sorted(set(universe(cfg).label_quote.values()))
    return "/".join(quotes) if len(quotes) > 1 else ""


def perp_note(cfg=None) -> str:
    """Why cross-quote pairs are dashed; empty when every compared contract has one quote."""
    u = universe(cfg)
    quotes = sorted(set(u.label_quote.values()))
    if len(quotes) < 2:
        return ""
    first = [u.venue_labels[ex] for ex, (q, _) in u.linear_venues.items() if q == quotes[0]]
    return (
        f"{quotes[0]} venues ({', '.join(first)}) vs {' / '.join(quotes[1:])} venues include the "
        f"{'/'.join(reversed(quotes))} price basis (not FX-adjusted): most of their edge is that "
        "basis, not an arb"
    )


def is_cross_quote(buy_label: str, sell_label: str, cfg=None) -> bool:
    """True when the two venue labels are quoted in different stablecoins (USDC vs USDT), so
    their edge contains the USDT/USDC basis. Unknown labels are never cross-quote."""
    lq = universe(cfg).label_quote
    qb, qs = lq.get(buy_label), lq.get(sell_label)
    return qb is not None and qs is not None and qb != qs


def cross_quote_expr(buy_col: str, sell_col: str, cfg=None) -> str:
    """Deephaven boolean formula, `is_cross_quote` of two venue-label columns."""
    label_quote = universe(cfg).label_quote

    def quote(col):
        expr = "``"
        for label, q in reversed(list(label_quote.items())):
            expr = f"{col} == `{label}` ? `{q}` : ({expr})"
        return f"({expr})"

    qb, qs = quote(buy_col), quote(sell_col)
    return f"!{qb}.isEmpty() && !{qs}.isEmpty() && !{qb}.equals({qs})"


def perp_membership(exchange: str, symbol: str, cfg=None):
    """(underlying, venue label) of a stored quote, or None when it is not compared: only the
    selected linear contract of each exchange (see the selection rule above)."""
    for inst in universe(cfg).instruments:
        if inst.exchange == exchange and inst.symbol == symbol:
            return inst.base, universe(cfg).linear_venues[exchange][1]
    return None


def membership_rows(cfg=None) -> list:
    """Every valid (exchange display name, stored symbol, underlying, venue label): the join table
    the notebook uses to apply `perp_membership` to the live quotes."""
    u = universe(cfg)
    return [
        (u.venue_labels[i.exchange], i.symbol, i.base, u.linear_venues[i.exchange][1])
        for i in u.instruments
    ]


def bbo_symbols(cfg=None) -> list:
    """Stored symbols of the compared perps, for the server-side filter of the `bbo`
    subscription: that table also holds spot top of book (`BTC-USD` of Coinbase / Kraken), which
    must never reach the board. `perp_membership` (exchange + exact symbol) is the second guard."""
    return sorted({sym for _, sym, _, _ in membership_rows(cfg)})


def book_symbols(cfg=None) -> list:
    """Same symbols for the `orderbooks` subscription: the table also holds every spot book
    and the other perps."""
    return bbo_symbols(cfg)


def venue_order(labels, cfg=None) -> list:
    """Display order of the file (Deribit, OKX, Binance, Bybit, Hyperliquid), then anything else
    alphabetically."""
    order = {lab: i for i, lab in enumerate(perp_labels(cfg))}
    return sorted(labels, key=lambda v: (order.get(v, len(order)), v))


def venue_label(exchange: str, cfg=None) -> str:
    """Display name of an `exchange` column value (unknown venues: Title Case)."""
    cfg = cfg if cfg is not None else feeds_config.load()
    return cfg.label(exchange)


def preset_fees(preset: str, labels, cfg=None) -> dict:
    """Fee (bps) per venue label for a preset; every label present."""
    if preset == ZERO_PRESET:
        return {lab: 0.0 for lab in labels}
    table = fee_presets(cfg).get(preset, {})
    return {lab: float(table.get(lab, FALLBACK_FEE_BPS)) for lab in labels}


def label_expr(column: str = "exchange", cfg=None) -> str:
    """Deephaven formula mapping the exchange column to its display label."""
    expr = f"{column}.replace(`_`, ` `)"  # fallback for unknown venues
    for ex, label in reversed(list(universe(cfg).venue_labels.items())):
        expr = f"{column} == `{ex}` ? `{label}` : ({expr})"
    return expr


def fee_expr(column: str, fees: dict, default: float = FALLBACK_FEE_BPS) -> str:
    """Deephaven formula: fee in bps of the venue label in `column` (nested ternary)."""
    expr = repr(float(default))
    for label, fee in reversed(list(fees.items())):
        expr = f"{column} == `{label}` ? {float(fee)!r} : ({expr})"
    return expr


# =============================================================================
# Edge math
# =============================================================================


def _ok(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def gross_edge_bps(ask: float, bid: float) -> float:
    """Edge of buying at `ask` and selling at `bid`, before fees (bps of the buy price)."""
    return (bid - ask) / ask * 1e4


def net_edge_bps(ask: float, bid: float, fee_buy_bps: float, fee_sell_bps: float) -> float:
    cost = ask * (1.0 + fee_buy_bps / 1e4)
    proceeds = bid * (1.0 - fee_sell_bps / 1e4)
    return (proceeds - cost) / cost * 1e4


def profit_usd(ask, bid, size, fee_buy_bps, fee_sell_bps) -> float:
    return size * (bid * (1.0 - fee_sell_bps / 1e4) - ask * (1.0 + fee_buy_bps / 1e4))


def is_stale(age_buy_s, age_sell_s, stale_s) -> bool:
    """True when either leg is older than `stale_s` (or an age is unknown)."""
    if not _ok(age_buy_s) or not _ok(age_sell_s):
        return True
    return max(age_buy_s, age_sell_s) > stale_s


def pair_metrics(
    ask, ask_sz, bid, bid_sz, age_buy_s, age_sell_s, fee_buy_bps, fee_sell_bps, stale_s, threshold
):
    """All metrics of one ordered pair; None values when a price or size is unusable."""
    if not (_ok(ask) and _ok(bid) and ask > 0 and bid > 0):
        return None
    size = min(ask_sz, bid_sz) if _ok(ask_sz) and _ok(bid_sz) else 0.0
    net = net_edge_bps(ask, bid, fee_buy_bps, fee_sell_bps)
    stale = is_stale(age_buy_s, age_sell_s, stale_s)
    return {
        "gross_bps": gross_edge_bps(ask, bid),
        "net_bps": net,
        "size": size,
        "size_usd": size * ask,
        "profit_usd": profit_usd(ask, bid, size, fee_buy_bps, fee_sell_bps),
        "stale": stale,
        "open": (not stale) and net > threshold and size > 0,
    }


def pair_columns_expr(stale_s: float, threshold: float, fees: dict) -> list:
    """Deephaven `update` formulas for a table with Ask, AskSz, Bid, BidSz, AskTs, BidTs, BuyEx,
    SellEx and SampleTs (the snapshot time), evaluated per snapshot. Same math as
    `pair_metrics`."""
    return [
        "FeeBuy = " + fee_expr("BuyEx", fees),
        "FeeSell = " + fee_expr("SellEx", fees),
        "AgeBuy = diffNanos(AskTs, SampleTs) / 1e9",
        "AgeSell = diffNanos(BidTs, SampleTs) / 1e9",
        "Age = max(0.0, max(AgeBuy, AgeSell))",  # receipt clock vs server clock: never < 0
        "GrossBps = (Bid - Ask) / Ask * 1e4",
        "NetBps = (Bid * (1 - FeeSell / 1e4) - Ask * (1 + FeeBuy / 1e4))"
        " / (Ask * (1 + FeeBuy / 1e4)) * 1e4",
        "Size = min(AskSz, BidSz)",
        "SizeUsd = Size * Ask",
        "ProfitUsd = Size * (Bid * (1 - FeeSell / 1e4) - Ask * (1 + FeeBuy / 1e4))",
        f"Stale = Age > {float(stale_s)!r}",
        f"Open = !Stale && NetBps > {float(threshold)!r} && Size > 0",
        "Status = Stale ? `STALE` : (Open ? `OPEN` : (GrossBps > 0 ? `GROSS` : `-`))",
        "Pair = BuyEx + ` > ` + SellEx",
    ]


def pair_columns_dyn(default_fee: float = FALLBACK_FEE_BPS) -> list:
    """Like `pair_columns_expr`, but fees, staleness and threshold are read from columns of the
    row instead of being baked into the formulas: the table must carry FeeBuyJ / FeeSellJ (null
    for a venue without a fee), StaleS and ThrBps, joined from a small live parameter table. A
    parameter edit then only updates that table; no derived table or chart is rebuilt."""
    d = repr(float(default_fee))
    out = []
    for c in pair_columns_expr(0.0, 0.0, {}):
        if c.startswith("FeeBuy ="):
            c = f"FeeBuy = isNull(FeeBuyJ) ? {d} : FeeBuyJ"
        elif c.startswith("FeeSell ="):
            c = f"FeeSell = isNull(FeeSellJ) ? {d} : FeeSellJ"
        elif c.startswith("Stale ="):
            c = "Stale = Age > StaleS"
        elif c.startswith("Open ="):
            c = "Open = !Stale && NetBps > ThrBps && Size > 0"
        out.append(c)
    return out


# =============================================================================
# Opportunity episodes
# =============================================================================


@dataclass
class Episode:
    id: int
    symbol: str
    buy: str
    sell: str
    start_ns: int
    last_ns: int
    peak_net_bps: float
    peak_gross_bps: float
    best_profit_usd: float
    best_size: float
    end_ns: int | None = None
    ticks: int = 1
    _emitted_ns: int = field(default=0, repr=False)

    @property
    def status(self) -> str:
        return "OPEN" if self.end_ns is None else "CLOSED"

    @property
    def duration_s(self) -> float:
        return ((self.end_ns if self.end_ns is not None else self.last_ns) - self.start_ns) / 1e9


KEEP_EPISODES = 5_000  # closed episodes kept (the smaller of this and KEEP_HOURS applies)
KEEP_HOURS = 24.0


class EpisodeTracker:
    """Turns a stream of book updates into opportunity episodes.

    An episode for (symbol, buy venue, sell venue) opens when the pair becomes an opportunity
    (fresh legs and net edge above `threshold_bps`) and closes when it is not any more (edge
    below the threshold, or a leg went stale). `peak_net_bps` is the best net edge seen,
    `best_profit_usd` the best USD profit at the executable size seen (a snapshot of the top of
    book, not a fill estimate: the book may move while you trade). `emit(episode)` is called when
    an episode opens, when it closes, and at most every `emit_every_s` while its peak grows.

    Closed episodes are kept for `keep_hours` and at most `keep_episodes` of them (`closed` is a
    deque in closing order, trimmed on every close and sweep), so memory and `stats()` stay bounded;
    open episodes are never dropped.

    Feed it with `on_quote` for every changed book, and call `sweep` on a timer so that a pair
    whose legs simply stop updating still goes stale and closes.
    """

    def __init__(
        self,
        emit=None,
        fees=None,
        stale_s=2.0,
        threshold_bps=0.0,
        emit_every_s=0.25,
        keep_episodes=KEEP_EPISODES,
        keep_hours=KEEP_HOURS,
    ):
        self.emit = emit or (lambda ep: None)
        self.fees = dict(fees or {})
        self.stale_s = float(stale_s)
        self.threshold_bps = float(threshold_bps)
        self.emit_every_ns = int(emit_every_s * 1e9)
        self.quotes = {}  # (symbol, venue label) -> (bid, bid_sz, ask, ask_sz, ts_ns)
        self.open = {}  # (symbol, buy, sell) -> Episode
        self.closed = deque()  # closed episodes, in order of closing (bounded, see _trim)
        self.keep_episodes = int(keep_episodes)
        self.keep_ns = int(keep_hours * 3600 * 1e9)
        self._next_id = 1

    @property
    def episodes(self):
        """Retained episodes (open and closed), in order of opening."""
        return sorted([*self.closed, *self.open.values()], key=lambda e: e.id)

    def _trim(self, now_ns):
        while self.closed and (
            len(self.closed) > self.keep_episodes or now_ns - self.closed[0].end_ns > self.keep_ns
        ):
            self.closed.popleft()

    def set_params(self, fees=None, stale_s=None, threshold_bps=None):
        if fees is not None:
            self.fees = dict(fees)
        if stale_s is not None:
            self.stale_s = float(stale_s)
        if threshold_bps is not None:
            self.threshold_bps = float(threshold_bps)

    def _fee(self, venue):
        return self.fees.get(venue, FALLBACK_FEE_BPS)

    def _evaluate(self, symbol, buy, sell, now_ns):
        qa, qb = self.quotes.get((symbol, buy)), self.quotes.get((symbol, sell))
        key = (symbol, buy, sell)
        m = None
        if qa is not None and qb is not None:
            m = pair_metrics(
                qa[2],
                qa[3],
                qb[0],
                qb[1],
                (now_ns - qa[4]) / 1e9,
                (now_ns - qb[4]) / 1e9,
                self._fee(buy),
                self._fee(sell),
                self.stale_s,
                self.threshold_bps,
            )
        ep = self.open.get(key)
        if m is not None and m["open"]:
            if ep is None:
                ep = Episode(
                    self._next_id,
                    symbol,
                    buy,
                    sell,
                    now_ns,
                    now_ns,
                    m["net_bps"],
                    m["gross_bps"],
                    m["profit_usd"],
                    m["size"],
                )
                self._next_id += 1
                self.open[key] = ep
                ep._emitted_ns = now_ns
                self.emit(ep)
            else:
                ep.last_ns = now_ns
                ep.ticks += 1
                grew = m["net_bps"] > ep.peak_net_bps
                if grew:
                    ep.peak_net_bps = m["net_bps"]
                    ep.peak_gross_bps = m["gross_bps"]
                if m["profit_usd"] > ep.best_profit_usd:
                    ep.best_profit_usd = m["profit_usd"]
                    ep.best_size = m["size"]
                    grew = True
                if grew and now_ns - ep._emitted_ns >= self.emit_every_ns:
                    ep._emitted_ns = now_ns
                    self.emit(ep)
        elif ep is not None:
            ep.end_ns = now_ns
            del self.open[key]
            self.closed.append(ep)
            self._trim(now_ns)
            self.emit(ep)

    def on_quote(self, symbol, venue, bid, bid_sz, ask, ask_sz, ts_ns, now_ns):
        """A book changed (best prices / sizes of `venue` for `symbol`)."""
        self.quotes[(symbol, venue)] = (bid, bid_sz, ask, ask_sz, ts_ns)
        for other in [v for (s, v) in self.quotes if s == symbol and v != venue]:
            self._evaluate(symbol, venue, other, now_ns)
            self._evaluate(symbol, other, venue, now_ns)

    def sweep(self, now_ns):
        """Re-evaluate the open episodes (time passes: legs go stale, parameters change)."""
        for symbol, buy, sell in list(self.open):
            self._evaluate(symbol, buy, sell, now_ns)
        self._trim(now_ns)

    def stats(self):
        done = self.episodes
        return {
            "count": len(done),
            "open": len(self.open),
            "profit_usd": sum(e.best_profit_usd for e in done),
        }


# =============================================================================
# Formatting
# =============================================================================


def fmt_bps(x, signed=True, decimals=2) -> str:
    if not _ok(x):
        return "-"
    return f"{x:+.{decimals}f}" if signed else f"{x:.{decimals}f}"


def fmt_usd(x, decimals=2) -> str:
    if not _ok(x):
        return "-"
    return f"-${abs(x):,.{decimals}f}" if x < 0 else f"${x:,.{decimals}f}"


def fmt_age(x) -> str:
    if not _ok(x):
        return "-"
    x = max(x, 0.0)  # a receipt stamp a few ms ahead of the server clock is age 0
    return f"{x * 1000:.0f} ms" if x < 1 else f"{x:.1f} s"


# =============================================================================
# Presentation logic (no UI objects: colours are deephaven.ui colour names / CSS strings)
# =============================================================================

UP, DOWN, WARN, MUTED = "positive", "negative", "notice", "gray-600"
ROW_PX = 16  # compact ui.table data row height
TABLE_PAD_PX = 36 + 12  # column header + horizontal scrollbar allowance


def table_px(n_rows: int) -> str:
    """Height (px) that shows `n_rows` compact rows without an internal scrollbar."""
    return f"{ROW_PX * n_rows + TABLE_PAD_PX}px"


def rows_of(data) -> list:
    """use_table_data dict-of-lists -> list of row dicts (empty before the first data)."""
    if not data:
        return []
    cols = list(data.keys())
    return [dict(zip(cols, vals)) for vals in zip(*(data[c] for c in cols))]


def finite(x):
    """`x` as a float, or None for None / NaN / inf / Deephaven's NULL_DOUBLE sentinel."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") and x > -1e300 else None


def best_level_expr(col: str, level_row: int) -> str:
    """Formula: best level of a double[][] book column (`level_row` 0 = prices, 1 = sizes),
    NULL when the side is empty."""
    arr = f"((double[][]){col})"
    return (
        f"isNull({col}) || {arr}.length < 2 || {arr}[0].length == 0 ? NULL_DOUBLE"
        f" : {arr}[{level_row}][0]"
    )


def cell_style(row, threshold):
    """(main text, sub text, text colour, background, glow) of one matrix cell."""
    if row is None:
        return "", "", None, "transparent", "none"
    net, gross = finite(row["NetBps"]), finite(row["GrossBps"])
    status = row["Status"]
    sub = f"gross {fmt_bps(gross)}  \u00b7  {fmt_usd(finite(row['SizeUsd']), 0)}"
    if net is None:
        return "-", "", MUTED, "transparent", "none"
    main = fmt_bps(net)
    if status == "STALE":
        return (
            main,
            f"stale ({fmt_age(finite(row['Age']))})",
            MUTED,
            "rgba(128,128,128,0.10)",
            "none",
        )
    if status == "OPEN":
        strength = min(max(net - threshold, 0.0) / 10.0, 1.0)
        bg = f"rgba(34,197,94,{0.30 + 0.45 * strength:.2f})"
        glow = f"0 0 {6 + 8 * strength:.0f}px rgba(34,197,94,{0.40 + 0.35 * strength:.2f})"
        return main, sub, UP, bg, glow
    if status == "GROSS":  # crossed before fees, eaten by fees (or below the threshold)
        return main, sub, WARN, "rgba(245,158,11,0.16)", "none"
    depth = min(abs(net) / 25.0, 1.0)
    return main, sub, DOWN, f"rgba(239,68,68,{0.04 + 0.16 * depth:.2f})", "none"


def kpi_summary(rows, max_rows, stats_rows, threshold) -> dict:
    """Values of the four KPI tiles from the rows of the live pairs, the 6-minute max and the
    episode statistics tables."""
    live = [r for r in rows if not r["Stale"] and finite(r["NetBps"]) is not None]
    best = max(live, key=lambda r: r["NetBps"]) if live else None
    in_money = [r for r in live if r["Open"]]
    mx_row = max_rows[0] if max_rows else None
    net = finite(best["NetBps"]) if best else None
    return {
        "n_rows": len(rows),
        "n_live": len(live),
        "best": best,
        "net": net,
        "best_color": UP if net is not None and net > threshold else DOWN,
        "best_basis": best is not None and is_cross_quote(best["BuyEx"], best["SellEx"]),
        "n_in_money": len(in_money),
        "n_basis": sum(1 for r in in_money if is_cross_quote(r["BuyEx"], r["SellEx"])),
        "n_gross": sum(1 for r in live if finite(r["GrossBps"]) is not None and r["GrossBps"] > 0),
        "mx_row": mx_row,
        "mx_net": finite(mx_row["NetBps"]) if mx_row else None,
        "n_episodes": int(stats_rows[0]["N"]) if stats_rows else 0,
        "profit": finite(stats_rows[0]["TotalProfit"]) if stats_rows else 0.0,
    }


# =============================================================================
# Live view model of the KPI tiles + matrix (pushed to the browser only when the text changes)
# =============================================================================

# columns of the per-underlying "board" table the view model reads (pairs of one underlying with
# the 6-minute max and the episode statistics joined on as columns, so one table, one listener and
# one render cover every tile and matrix cell of a sample)
LIVE_COLUMNS = (
    "BuyEx", "SellEx", "Pair", "NetBps", "GrossBps", "SizeUsd", "Age", "Status", "Stale", "Open",
    "ThrBps", "MaxPair", "MaxNet", "N", "TotalProfit",
)  # fmt: skip
_NULL_LONG_LIMIT = -(2**62)  # Deephaven's NULL_LONG (Long.MIN_VALUE) and anything near it


def _py(v):
    """numpy scalar -> plain Python value (numpy bool / float / int compare and format alike, but
    the view model must be hashable and cheap to compare)."""
    item = getattr(v, "item", None)
    return item() if item is not None and not isinstance(v, (str, bytes)) else v


class RowCache:
    """The current rows of a small ticking table, rebuilt from table-listener updates (removed,
    added, modified, modified_prev: dicts of column -> values, as `TableUpdate.removed(cols)`
    etc. give them).
    Keyed by `key_cols` (unique per row); insertion order is kept for unchanged keys."""

    def __init__(self, key_cols=("BuyEx", "SellEx")):
        self.key_cols = tuple(key_cols)
        self.rows: dict = {}

    @staticmethod
    def _iter(part):
        if not part:
            return
        cols = list(part.keys())
        for vals in zip(*(part[c] for c in cols)):
            yield {c: _py(v) for c, v in zip(cols, vals)}

    def apply(self, removed=None, added=None, modified=None, modified_prev=None) -> None:
        """`modified_prev`: the previous values of the modified rows (a row may change its key)."""
        for part in (removed, modified_prev):
            for r in self._iter(part):
                self.rows.pop(tuple(r[k] for k in self.key_cols), None)
        for part in (added, modified):
            for r in self._iter(part):
                self.rows[tuple(r[k] for k in self.key_cols)] = r

    def values(self) -> list:
        return list(self.rows.values())


def kpi_tiles(rows, max_rows, stats_rows, threshold) -> tuple:
    """(label, value, sub, colour) of the four KPI tiles (the text `ca_kpis` shows)."""
    k = kpi_summary(rows, max_rows, stats_rows, threshold)
    best, net, mx_row, mx_net = k["best"], k["net"], k["mx_row"], k["mx_net"]
    n_in_money, n_basis, n_ep = k["n_in_money"], k["n_basis"], k["n_episodes"]
    if best:
        best_sub = best["Pair"] + (f"  ({basis_label()} basis)" if k["best_basis"] else "")
    else:
        best_sub = "every pair is stale" if rows else "waiting for quotes"
    return (
        (
            "Best live net edge",
            fmt_bps(net) + " bp" if net is not None else "-",
            best_sub,
            k["best_color"] if best else None,
        ),
        (
            "Pairs in the money",
            f"{n_in_money} / {k['n_live']}",
            f"{n_basis} USDC vs USDT (basis)  ·  net > {fmt_bps(threshold, False)} bp"
            f"  ·  {k['n_gross']} crossed gross",
            (WARN if n_basis == n_in_money else UP) if n_in_money else None,
        ),
        (
            "Max net edge, last ~6 min",
            fmt_bps(mx_net) + " bp" if mx_net is not None else "-",
            f"{mx_row['Pair']}" if mx_row else "fresh quotes only",
            (UP if mx_net is not None and mx_net > threshold else WARN) if mx_row else None,
        ),
        (
            "Opportunities seen (all underlyings)",
            f"{n_ep:,}",
            f"est. profit at top-of-book size {fmt_usd(k['profit'], 0)}",
            "accent-600" if n_ep else None,
        ),
    )


def live_model(rows, threshold=None) -> tuple:
    """View model of one underlying from its board rows (`LIVE_COLUMNS`): (tiles, venues, cells),
    only strings / numbers, so two models compare equal exactly when the browser would show the
    same thing. `cells`: (buy, sell, main, sub, colour, background, glow, basis) per ordered pair.
    The threshold is the one the rows were computed with (ThrBps), `threshold` only a fallback."""
    if rows:
        thr = finite(rows[0].get("ThrBps"))
        if thr is not None:
            threshold = thr
    threshold = float(threshold or 0.0)
    head = rows[0] if rows else {}
    mx_net = finite(head.get("MaxNet"))
    max_rows = [{"Pair": head.get("MaxPair"), "NetBps": mx_net}] if mx_net is not None else []
    n = head.get("N")
    n = int(n) if isinstance(n, (int, float)) and n == n and n > _NULL_LONG_LIMIT else 0
    stats_rows = [{"N": n, "TotalProfit": finite(head.get("TotalProfit")) or 0.0}] if rows else []
    tiles = kpi_tiles(rows, max_rows, stats_rows, threshold)
    by_pair = {(r["BuyEx"], r["SellEx"]): r for r in rows}
    venues = tuple(venue_order({r["BuyEx"] for r in rows} | {r["SellEx"] for r in rows}))
    cells = tuple(
        (buy, sell)
        + tuple(cell_style(by_pair.get((buy, sell)), threshold))
        + (is_cross_quote(buy, sell),)
        for buy in venues
        for sell in venues
        if buy != sell
    )
    return tiles, venues, cells
