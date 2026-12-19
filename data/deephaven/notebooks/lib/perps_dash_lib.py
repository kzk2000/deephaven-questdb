"""
Pure-Python (numpy only) math and reference data for the perpetual-futures dashboard.

Kept free of Deephaven imports so it is unit-tested server-free
(docker/cryptofeed/tests/unit/test_perps_dash_lib.py). perps_dashboard.py uses the venue
registry (read from config/ through feeds_config.py), the perps_liquidity column names, the
coverage helpers and the formatting. The book math (depth_within, walk_book, liquidity_row) re-derives the ingest's perps_liquidity metrics
from a stored book, as an independent reference for cross-checks.

Book conventions (orderbooks table): per side two arrays, prices and sizes in BASE coin (already
normalized for inverse and contract venues), at most 20 levels. Level notional in USD is
price * size for both linear and inverse perps (USDT/USDC treated as USD).

Sign conventions:
    spread_bps   (best_ask - best_bid) / mid * 1e4
    slippage     cost versus mid in bps, positive = worse than mid, for both buy and sell
                 (so it includes the half spread: a $1 market buy on a 1 bp book costs ~0.5 bp)
    truncated    the levels given did not cover the request (depth band wider than the book's
                 reach, or order bigger than the book): the number is a lower bound
"""

from __future__ import annotations

from dataclasses import dataclass

import feeds_config
import numpy as np

# =============================================================================
# Venues and instruments (data, not layout: config/feeds.yaml + config/exchanges/*.yaml)
# =============================================================================

DASHBOARD = "perps"  # the `dashboards` tag a symbol needs to be excluded or limited
MIN_VENUES = 2  # a base coin is shown when this many exchanges list it
CONTRACT_TYPES = ("linear", "inverse")


@dataclass(frozen=True)
class Venue:
    exchange: str  # value of the `exchange` column
    label: str  # short display name
    symbols: tuple  # the perps of the shown assets this exchange lists, stored names
    note: str  # shown when the venue has no data, explains the likely reason
    # Seconds without a new row before the venue is STALE: per venue because cadences differ
    # (Hyperliquid's public book arrives only every few seconds, the others many times a second)
    stale_after_s: float
    # what limits this venue's published book (shown in the dashboard's "Book coverage" tooltip)
    coverage_note: str
    color: str  # chart colour of the venue's series (USDT, USD)
    color_alt: str  # chart colour of its USDC series


def _config(cfg):
    return cfg if cfg is not None else feeds_config.load()


def assets(cfg=None) -> tuple:
    """Base coins of the dashboard: listed by at least MIN_VENUES perps exchanges (a symbol
    tagged for another dashboard only does not count), in file order."""
    return tuple(_config(cfg).perp_assets(DASHBOARD, MIN_VENUES))


def venues(cfg=None) -> tuple:
    """The perps exchanges that list at least one shown asset, in file order."""
    cfg = _config(cfg)
    shown = set(assets(cfg))
    out = []
    for name in cfg.exchange_names("perp"):
        venue = cfg.venue(name)
        symbols = tuple(
            i.symbol for i in venue.instruments if i.in_dashboard(DASHBOARD) and i.base in shown
        )
        if symbols:
            ex = venue.exchange
            out.append(
                Venue(
                    name,
                    ex.display_name,
                    symbols,
                    ex.no_data_note,
                    ex.stale_after_s,
                    ex.book_note,
                    ex.color,
                    ex.color_alt,
                )
            )
    return tuple(out)


def spot_reference_exchanges(cfg=None) -> tuple:
    """Spot exchanges whose last trade prices form the reference price for basis."""
    return tuple(_config(cfg).spot_exchanges())


def coverage_note(exchange: str, cfg=None) -> str:
    """Why this venue's published book reaches only so far (tooltip text)."""
    for venue in venues(cfg):
        if venue.exchange == exchange:
            return venue.coverage_note
    return ""


def instrument_rows(cfg=None) -> list[dict]:
    """One row per (venue, perp) with display labels, in file order."""
    cfg = _config(cfg)
    shown = set(assets(cfg))
    rows = []
    for order, venue in enumerate(venues(cfg)):
        by_symbol = {i.symbol: i for i in cfg.venue(venue.exchange).instruments}
        for symbol in venue.symbols:
            inst = by_symbol[symbol]
            if inst.base not in shown:
                continue
            # Inverse perps are all USD quoted, so the venue name alone is unambiguous;
            # linear venues can list both USDT and USDC books, so the quote is part of the name
            series = venue.label if inst.contract == "inverse" else f"{venue.label} {inst.quote}"
            rows.append(
                {
                    "exchange": venue.exchange,
                    "symbol": symbol,
                    "Venue": venue.label,
                    "Series": series,
                    "Asset": inst.base,
                    "Quote": inst.quote,
                    "Ctype": inst.contract,
                    "Note": venue.note,
                    # a linear contract in the exchange's secondary stable quote (Bybit's USDC
                    # next to USDT) takes the exchange's alternate colour
                    "Alt": inst.contract == "linear"
                    and inst.quote != cfg.exchange(venue.exchange).linear_quote(),
                    "VenueOrder": order,
                    "StaleAfter": venue.stale_after_s,
                }
            )
    return rows


def venue_colors(cfg=None) -> dict:
    """display label -> (colour, colour of its USDC series)."""
    return {v.label: (v.color, v.color_alt) for v in venues(cfg)}


def family_rows(asset: str, ctype: str, cfg=None) -> list[dict]:
    """Instruments of one family (e.g. BTC linear) across every venue."""
    return [r for r in instrument_rows(cfg) if r["Asset"] == asset and r["Ctype"] == ctype]


def venue_status(book_age_s, trade_age_s, stale_after_s: float = 15.0) -> str:
    """LIVE when the book (or, without a book, the last trade) is fresh; STALE when data exists
    but is old; NO DATA when nothing was ever received (e.g. a venue whose feed is down)."""
    ages = [a for a in (book_age_s, trade_age_s) if _is_num(a)]
    if not ages:
        return "NO DATA"
    if _is_num(book_age_s):
        return "LIVE" if book_age_s <= stale_after_s else "STALE"
    # No book (only trades): trades on a quiet perp can be minutes apart, so be more lenient
    return "LIVE" if trade_age_s <= 4 * stale_after_s else "STALE"


# =============================================================================
# Order book math (vectorized per book; a book has <= 20 levels per side)
# =============================================================================

BPS = 1e4
EPS_BPS = 1e-6  # tolerance for "level exactly at the band edge"


def _is_num(x) -> bool:
    try:
        return x is not None and bool(np.isfinite(float(x)))
    except (TypeError, ValueError):
        return False


def clean_side(px, sz, is_bid: bool) -> tuple[np.ndarray, np.ndarray]:
    """Drop NULL / NaN / non-positive levels and sort best first (bids descending).

    Deephaven passes NULL arrays as None and NULL doubles as NaN or the DH null sentinel
    (-Double.MAX_VALUE), all of which are removed by the positivity mask.
    """
    if px is None or sz is None:
        return np.empty(0), np.empty(0)
    px = np.asarray(px, dtype=np.float64).ravel()
    sz = np.asarray(sz, dtype=np.float64).ravel()
    n = min(px.size, sz.size)
    px, sz = px[:n], sz[:n]
    ok = np.isfinite(px) & np.isfinite(sz) & (px > 0) & (sz > 0)
    px, sz = px[ok], sz[ok]
    order = np.argsort(-px if is_bid else px, kind="stable")
    return px[order], sz[order]


def mid_spread(bid_px: np.ndarray, ask_px: np.ndarray) -> tuple[float, float]:
    """Mid price and spread in bps from cleaned (best-first) sides; NaN if a side is empty."""
    if bid_px.size == 0 or ask_px.size == 0:
        return np.nan, np.nan
    bid, ask = bid_px[0], ask_px[0]
    mid = 0.5 * (bid + ask)
    return mid, (ask - bid) / mid * BPS


def depth_within(px, sz, mid: float, bps: float, is_bid: bool) -> tuple[float, bool]:
    """USD notional resting within `bps` of mid on one side, and whether it is truncated.

    Truncated (a lower bound) when every stored level is inside the band: the band may extend
    beyond the 20 visible levels, so deeper liquidity inside it is unseen.
    """
    if px.size == 0 or not np.isfinite(mid):
        return np.nan, True
    # Compare distances (same formula and tolerance as depth_curve) so both always agree
    inside = np.abs(px / mid - 1) * BPS <= bps + EPS_BPS
    usd = float(np.sum(px[inside] * sz[inside]))
    return usd, bool(inside.all())


def walk_book(px, sz, notional_usd: float, mid: float, is_bid: bool):
    """Fill a market order of `notional_usd` against one side (sell hits bids, buy lifts asks).

    Returns (avg_price, slippage_bps_vs_mid, filled_usd, truncated). When the visible book is
    smaller than the order, the whole visible book is consumed and truncated=True: the
    slippage then describes only the filled part and the true cost is higher (a lower bound).
    """
    if px.size == 0 or not np.isfinite(mid) or not notional_usd > 0:
        return np.nan, np.nan, 0.0, True
    level_usd = px * sz
    cum = np.cumsum(level_usd)
    if cum[-1] < notional_usd:
        filled_usd = float(cum[-1])
        base = float(np.sum(sz))
        truncated = True
    else:
        # k = first level at which the cumulative notional reaches the order size
        k = int(np.searchsorted(cum, notional_usd, side="left"))
        prev = float(cum[k - 1]) if k > 0 else 0.0
        base = float(np.sum(sz[:k])) + (notional_usd - prev) / px[k]
        filled_usd = float(notional_usd)
        truncated = False
    avg = filled_usd / base
    slip = (1 - avg / mid) * BPS if is_bid else (avg / mid - 1) * BPS
    return avg, slip, filled_usd, truncated


# =============================================================================
# Formatting (one place, so every card and label uses the same units and precision)
# =============================================================================


DEFAULT_PRICE_DECIMALS_BY_ASSET = {
    "BTC": 1
}  # display precision by base coin; the default suits the others
DEFAULT_PRICE_DECIMALS = 2


def price_decimals(asset: str) -> int:
    return DEFAULT_PRICE_DECIMALS_BY_ASSET.get(asset, DEFAULT_PRICE_DECIMALS)


def fmt_price(x, asset: str = "") -> str:
    return f"{x:,.{price_decimals(asset)}f}" if _is_num(x) else "-"


def fmt_usd(x) -> str:
    """$1.23M / $456.7k / $812: compact USD notional."""
    if not _is_num(x):
        return "-"
    a = abs(x)
    sign = "-" if x < 0 else ""
    if a >= 1e9:
        return f"{sign}${a / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}${a / 1e6:,.2f}M"
    if a >= 1e3:
        return f"{sign}${a / 1e3:,.1f}k"
    return f"{sign}${a:,.0f}"


def fmt_bps(x, signed: bool = False, decimals: int = 2) -> str:
    if not _is_num(x):
        return "-"
    return f"{x:+,.{decimals}f} bp" if signed else f"{x:,.{decimals}f} bp"


def fmt_base(x, asset: str) -> str:
    return f"{x:,.2f} {asset}" if _is_num(x) else "-"


# =============================================================================
# perps_liquidity schema (written by the ingest from the full in-memory book, ~1 row/s per
# instrument). liquidity_row() computes the same columns from a stored book, as an
# independent reference for cross-checks.
# =============================================================================

BUCKETS_BPS = (1, 2, 3, 5, 10, 25, 50, 100)
NOTIONALS = {
    "10k": 10_000,
    "50k": 50_000,
    "100k": 100_000,
    "250k": 250_000,
    "500k": 500_000,
    "1m": 1_000_000,
    "5m": 5_000_000,
}
NOTIONAL_LABELS = {k: "$" + k.upper().replace("K", "k") for k in NOTIONALS}  # "$10k", "$1M"


def depth_col(side: str, bps: int) -> str:
    return f"{side}_usd_{bps}bp"


def slip_col(direction: str, key: str) -> str:
    return f"{direction}_slip_bps_{key}"


LIQ_COLUMNS = (
    ("mid", "best_bid", "best_ask", "spread_bps")
    + ("bid_levels", "ask_levels", "bid_reach_bps", "ask_reach_bps")
    + tuple(depth_col("bid", b) for b in BUCKETS_BPS)
    + tuple(depth_col("ask", b) for b in BUCKETS_BPS)
    + tuple(slip_col("buy", k) for k in NOTIONALS)
    + tuple(slip_col("sell", k) for k in NOTIONALS)
)


def liquidity_row(bid_px, bid_sz, ask_px, ask_sz) -> np.ndarray:
    """Values in LIQ_COLUMNS order for one book. NaN = undefined; a slippage is NaN when the
    book cannot fill the order (the table's NULL rule: 'more than the visible book')."""
    bp, bs = clean_side(bid_px, bid_sz, True)
    ap, asz = clean_side(ask_px, ask_sz, False)
    mid, spread = mid_spread(bp, ap)
    ok = np.isfinite(mid)
    out = [
        mid,
        bp[0] if bp.size else np.nan,
        ap[0] if ap.size else np.nan,
        spread,
        float(bp.size),
        float(ap.size),
        (1 - bp[-1] / mid) * BPS if bp.size and ok else np.nan,
        (ap[-1] / mid - 1) * BPS if ap.size and ok else np.nan,
    ]
    out += [depth_within(bp, bs, mid, b, True)[0] for b in BUCKETS_BPS]
    out += [depth_within(ap, asz, mid, b, False)[0] for b in BUCKETS_BPS]
    for px, sz, is_bid in ((ap, asz, False), (bp, bs, True)):
        for n in NOTIONALS.values():
            _, slip, _, truncated = walk_book(px, sz, n, mid, is_bid)
            out.append(np.nan if truncated else slip)
    return np.asarray(out, dtype=np.float64)


def is_lower_bound(reach_bps, bucket_bps) -> bool:
    """A depth bucket wider than the published book's reach is only a lower bound.

    Unknown reach (NULL) counts as a lower bound: we cannot claim the bucket is complete."""
    return not (_is_num(reach_bps) and reach_bps >= bucket_bps - EPS_BPS)


def common_coverage(reaches) -> list[int]:
    """Buckets that every venue's book fully covers (apples-to-apples comparison set).

    `reaches` = one min(bid_reach, ask_reach) per venue with data; empty input -> []."""
    vals = [r for r in reaches if _is_num(r)]
    if not vals:
        return []
    floor = min(vals)
    return [b for b in BUCKETS_BPS if b <= floor + EPS_BPS]


def ratio_text(ref, other) -> str:
    """'2.4x' style multiple of ref over other (for 'Deribit vs best other' rows)."""
    if not (_is_num(ref) and _is_num(other)) or other <= 0:
        return "-"
    r = ref / other
    return f"{r:,.1f}x" if r >= 0.995 else f"{r:,.2f}x"


# =============================================================================
# Dashboard helpers (moved out of perps_dashboard.py so they are unit-tested)
# =============================================================================

# start of the raw-trades part of the rolling windows (see windows_sql)
RAW_FROM = "dateadd('s', -20, timestamp_floor('10s', now()))"


def windows_sql(windows: dict) -> str:
    """One row per instrument with a trade in the last hour, with every window's figures as
    columns. A GROUP BY per window would drop an instrument that went quiet, and the feed
    would then keep showing its last (stale) row; conditional sums return 0 instead.
    Buckets are 10 s, so a window is [floor(now, 10 s) - N min, now] (N min + open bucket).
    `windows` maps a label to minutes, e.g. {"1m": 1, "5m": 5}."""
    cols = []
    for label, minutes in windows.items():
        cond = f"timestamp >= dateadd('m', -{minutes}, timestamp_floor('10s', now()))"
        for out, expr in (
            ("open", "open"),
            ("usd", "notional_usd"),
            ("base", "volume_base"),
            ("buy", "buy_notional_usd"),
            ("sell", "sell_notional_usd"),
            ("trades", "trades"),
        ):
            if out == "open":  # price at the start of the window: first bucket inside it
                cols.append(f"first_not_null(CASE WHEN {cond} THEN open END) AS open_{label}")
            else:
                zero = "0" if out == "trades" else "0.0"
                cols.append(f"sum(CASE WHEN {cond} THEN {expr} ELSE {zero} END) AS {out}_{label}")
    # perps_trades_10s refreshes only CLOSED buckets (REFRESH IMMEDIATE PERIOD(SAMPLE BY INTERVAL):
    # one write per bucket, 2 s after it closed, instead of a rewrite of the open one per trade
    # commit). The newest three buckets (the open one and the two just closed, which the view
    # may not have written yet) are aggregated from raw trades with the view's own expressions;
    # older buckets come from the view. The split point is one timestamp, so no bucket is
    # counted twice.
    return f"""
        SELECT exchange, symbol, last(close) AS last_px, max(timestamp) AS last_bucket,
            {", ".join(cols)}
        FROM (
            SELECT timestamp, exchange, symbol, open, close, volume_base, notional_usd,
                buy_notional_usd, sell_notional_usd, trades
            FROM perps_trades_10s
            WHERE timestamp >= dateadd('h', -1, now()) AND timestamp < {RAW_FROM}
            UNION ALL
            SELECT timestamp, exchange, symbol,
                first(price) AS open, last(price) AS close,
                sum(size) AS volume_base,
                sum(notional_usd) AS notional_usd,
                sum(CASE WHEN side = 'buy' THEN notional_usd ELSE 0.0 END) AS buy_notional_usd,
                sum(CASE WHEN side = 'sell' THEN notional_usd ELSE 0.0 END) AS sell_notional_usd,
                count() AS trades
            FROM trades
            WHERE contract_type <> 'spot' AND timestamp >= {RAW_FROM}
            SAMPLE BY 10s
        )
        GROUP BY exchange, symbol"""


def num(x):
    """Row value -> float or None (pandas gives NaN / NaT / None for Deephaven NULL)."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if np.isfinite(f) else None


def age_s(ts, now_ns):
    """Seconds between a pandas Timestamp and `now_ns`; None for a missing / NaT value."""
    try:
        if ts is None or ts != ts:  # None or NaT
            return None
        return (now_ns - ts.value) / 1e9
    except (AttributeError, TypeError, ValueError):
        return None


def rows(data):
    """use_table_data dict-of-lists -> list of row dicts (empty when no data yet)."""
    if not data:
        return []
    cols = list(data.keys())
    return [dict(zip(cols, vals)) for vals in zip(*(data[c] for c in cols))]


def row_status(row, ts_col, now_ns, default_stale_s: float = 15.0) -> str:
    stale_after = num(row.get("StaleAfter")) or default_stale_s
    return venue_status(age_s(row.get(ts_col), now_ns), None, stale_after)


def reach(row, side):
    if side == "bid":
        return num(row.get("bid_reach_bps"))
    if side == "ask":
        return num(row.get("ask_reach_bps"))
    b, a = num(row.get("bid_reach_bps")), num(row.get("ask_reach_bps"))
    return None if b is None or a is None else min(b, a)


def row_depth(row, side, bucket):
    """(USD within `bucket` bp on `side`, is_lower_bound) for one liquidity row."""
    if side == "both":
        b = num(row.get(depth_col("bid", bucket)))
        a = num(row.get(depth_col("ask", bucket)))
        val = None if b is None or a is None else b + a
    else:
        val = num(row.get(depth_col(side, bucket)))
    return val, is_lower_bound(reach(row, side), bucket)


def fmt_reach(value):
    if value is None:
        return "-"
    return f"{value:,.0f} bp" if value >= 100 else f"{value:,.1f} bp"


def signed_color(x, eps=0.0, up="positive", down="negative", missing="gray-600"):
    """Colour token for a signed number: `up` above eps, `down` below -eps, None in between,
    `missing` (the muted token) for a missing value."""
    if x is None:
        return missing
    if x > eps:
        return up
    if x < -eps:
        return down
    return None
