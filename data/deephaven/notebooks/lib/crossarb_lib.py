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

# =============================================================================
# Venues and fees
# =============================================================================

# exchange column value -> (label, colour)
VENUES = {
    "COINBASE": ("Coinbase", "#4f7cff"),
    "BITSTAMP": ("Bitstamp", "#22c55e"),
    "KRAKEN": ("Kraken", "#a78bfa"),
    "DERIBIT": ("Deribit", "#38bdf8"),
    "OKX": ("OKX", "#e5e7eb"),
    "BINANCE_FUTURES": ("Binance", "#f0b90b"),
    "BYBIT": ("Bybit", "#fb923c"),
    "HYPERLIQUID": ("Hyperliquid", "#34d399"),
}

# Taker fees in bps per venue. Public headline schedules differ by tier and by product, so these
# are presets, not facts: the dashboard lets you edit every number.
#   retail: entry-tier taker schedule (rounded)
#   pro:    high-volume tier, roughly 1-2 bps
#   zero:   no fees, shows the raw (gross) edge
FEE_PRESETS = {
    "Retail": {
        "Coinbase": 5.0,
        "Bitstamp": 4.0,
        "Kraken": 4.0,
        "Deribit": 5.0,
        "Deribit (USDC)": 5.0,
        "OKX (USDT)": 5.0,
        "Binance (USDT)": 4.5,
        "Bybit (USDT)": 5.5,
        "Hyperliquid (USDC)": 4.5,
        "OKX": 5.0,
        "Binance": 4.5,
        "Bybit": 5.5,
        "Hyperliquid": 4.5,
    },
    "Pro": {
        "Coinbase": 2.0,
        "Bitstamp": 2.0,
        "Kraken": 2.0,
        "Deribit": 1.5,
        "Deribit (USDC)": 1.5,
        "OKX (USDT)": 2.0,
        "Binance (USDT)": 1.7,
        "Bybit (USDT)": 2.0,
        "Hyperliquid (USDC)": 2.5,
        "OKX": 2.0,
        "Binance": 1.7,
        "Bybit": 2.0,
        "Hyperliquid": 2.5,
    },
    "Zero": {},
}
DEFAULT_PRESET = "Pro"
FALLBACK_FEE_BPS = 2.0  # a venue that is not in the table


# Linear perpetuals on five venues, compared per underlying. Each venue lists one linear
# contract per underlying: Deribit's and Hyperliquid's are USDC-quoted, the others USDT-quoted. Inverse (-USD-PERP)
# contracts are excluded everywhere (different size/PnL units), and so are the venues' other quote
# currencies (Bybit's USDC perps). Deribit and Hyperliquid are USDC-quoted, the rest USDT, so
# USDC-vs-USDT pairs also contain the USDT/USDC basis; it is not FX-adjusted. A venue that
# updates slowly (Hyperliquid) simply shows STALE cells when its quote is older than the guard.
UNDERLYINGS = ("BTC", "ETH", "SOL")
# exchange column value -> (quote currency, display label)
LINEAR_PERP_VENUES = {
    "DERIBIT": ("USDC", "Deribit (USDC)"),
    "OKX": ("USDT", "OKX (USDT)"),
    "BINANCE_FUTURES": ("USDT", "Binance (USDT)"),
    "BYBIT": ("USDT", "Bybit (USDT)"),
    "HYPERLIQUID": ("USDC", "Hyperliquid (USDC)"),
}
PERP_LABELS = tuple(label for _, label in LINEAR_PERP_VENUES.values())
PERP_NOTE = (
    "USDC venues (Deribit, Hyperliquid) vs USDT venues include the USDT/USDC price basis"
    " (not FX-adjusted): most of their edge is that basis, not an arb"
)
_LABEL_QUOTE = {label: quote for quote, label in LINEAR_PERP_VENUES.values()}


def is_cross_quote(buy_label: str, sell_label: str) -> bool:
    """True when the two venue labels are quoted in different stablecoins (USDC vs USDT), so
    their edge contains the USDT/USDC basis. Unknown labels are never cross-quote."""
    qb, qs = _LABEL_QUOTE.get(buy_label), _LABEL_QUOTE.get(sell_label)
    return qb is not None and qs is not None and qb != qs


def cross_quote_expr(buy_col: str, sell_col: str) -> str:
    """Deephaven boolean formula, `is_cross_quote` of two venue-label columns."""

    def quote(col):
        expr = "``"
        for label, q in reversed(list(_LABEL_QUOTE.items())):
            expr = f"{col} == `{label}` ? `{q}` : ({expr})"
        return f"({expr})"

    qb, qs = quote(buy_col), quote(sell_col)
    return f"!{qb}.isEmpty() && !{qs}.isEmpty() && !{qb}.equals({qs})"


def perp_membership(exchange: str, symbol: str):
    """(underlying, venue label) of a stored quote, or None when it is not compared.

    Only the linear contract of each venue for BTC / ETH / SOL: `X-USDC-PERP` on DERIBIT and
    HYPERLIQUID, `X-USDT-PERP` on OKX, BINANCE_FUTURES and BYBIT.
    """
    spec = LINEAR_PERP_VENUES.get(exchange)
    if spec is None:
        return None
    quote, label = spec
    for base in UNDERLYINGS:
        if symbol == f"{base}-{quote}-PERP":
            return base, label
    return None


def membership_rows() -> list:
    """Every valid (exchange display name, stored symbol, underlying, venue label): the join table
    the notebook uses to apply `perp_membership` to the live quotes."""
    rows = []
    for ex, (quote, label) in LINEAR_PERP_VENUES.items():
        for base in UNDERLYINGS:
            sym = f"{base}-{quote}-PERP"
            assert perp_membership(ex, sym) == (base, label)
            rows.append((venue_label(ex), sym, base, label))
    return rows


def bbo_symbols() -> list:
    """Stored symbols of the compared perps (`X-USDT-PERP` / `X-USDC-PERP`), for the server-side
    filter of the `bbo` subscription: that table also holds spot top of book (`BTC-USD` of
    Coinbase / Kraken), which must never reach the board. `perp_membership` (exchange + exact
    symbol) is the second guard."""
    return sorted({sym for _, sym, _, _ in membership_rows()})


def book_symbols() -> list:
    """Same symbols for the `orderbooks` subscription (Hyperliquid is stored as `-USDC-PERP` in
    both tables): the table also holds every spot book and the other perps."""
    return bbo_symbols()


def venue_order(labels) -> list:
    """Display order: Deribit, OKX, Binance, Bybit, Hyperliquid (then anything else alphabetically)."""
    order = {lab: i for i, lab in enumerate(PERP_LABELS)}
    return sorted(labels, key=lambda v: (order.get(v, len(order)), v))


def venue_label(exchange: str) -> str:
    """Display name of an `exchange` column value (unknown venues: Title Case)."""
    if exchange in VENUES:
        return VENUES[exchange][0]
    return str(exchange).replace("_", " ").title()


def venue_color(label: str) -> str:
    for lab, color in VENUES.values():
        if lab == label:
            return color
    return "#9ca3af"


def preset_fees(preset: str, labels) -> dict:
    """Fee (bps) per venue label for a preset; every label present."""
    table = FEE_PRESETS.get(preset, {})
    if preset == "Zero":
        return {lab: 0.0 for lab in labels}
    return {lab: float(table.get(lab, FALLBACK_FEE_BPS)) for lab in labels}


def label_expr(column: str = "exchange") -> str:
    """Deephaven formula mapping the exchange column to its display label."""
    expr = f"{column}.replace(`_`, ` `)"  # fallback for unknown venues
    for ex, (label, _) in reversed(list(VENUES.items())):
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
