"""
Order book liquidity metrics, computed at ingest from the full in-memory book of a perp venue:
spread, USD depth within N bps of mid and market-order slippage (`compute_liquidity`), plus the
aggregated-book extension some venues need to reach beyond their raw book (`DeepBooks`).
Sizes passed in are base coin (see perps.SizeSpec). Pure numpy, no network.
"""

import math
import threading
import time
from typing import Callable, Dict

import numpy as np

# $ notional resting within this many bps of mid, and slippage for market orders of these sizes
DEPTH_BPS = (1, 2, 3, 5, 10, 25, 50, 100)
SLIPPAGE_NOTIONALS = (10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 5_000_000)


def notional_label(notional: int) -> str:
    """10_000 -> "10k", 1_000_000 -> "1m", 50 -> "50" (used in column names)."""
    if notional >= 1_000_000:
        return f"{notional // 1_000_000}m"
    if notional >= 1000:
        return f"{notional // 1000}k"
    return str(notional)


# Ordered column layout of the perps_liquidity table (after timestamp / exchange / symbol /
# contract_type). DOUBLE unless listed in LIQUIDITY_LONG_COLUMNS.
LIQUIDITY_LONG_COLUMNS = ("bid_levels", "ask_levels")
LIQUIDITY_DOUBLE_COLUMNS = (
    ("mid", "best_bid", "best_ask", "spread_bps", "bid_reach_bps", "ask_reach_bps")
    + tuple(f"bid_usd_{n}bp" for n in DEPTH_BPS)
    + tuple(f"ask_usd_{n}bp" for n in DEPTH_BPS)
    + tuple(f"buy_slip_bps_{notional_label(n)}" for n in SLIPPAGE_NOTIONALS)
    + tuple(f"sell_slip_bps_{notional_label(n)}" for n in SLIPPAGE_NOTIONALS)
)


def _walk(prices: np.ndarray, base_sizes: np.ndarray, notional: float):
    """Average fill price of a market order for `notional` USD, or None if the book is too thin.

    `prices` run from best outward. Level k is consumed fully (price * size dollars) until the
    order is filled, with a partial fill on the last level.
    """
    level_usd = prices * base_sizes
    cumulative = np.cumsum(level_usd)
    if len(cumulative) == 0 or cumulative[-1] < notional:
        return None
    k = int(np.searchsorted(cumulative, notional))  # first level where cumulative >= notional
    spent_before = cumulative[k - 1] if k > 0 else 0.0
    quantity = float(base_sizes[:k].sum()) + (notional - spent_before) / prices[k]
    return notional / quantity


def bucket_step(price: float, n_sig_figs: int) -> float:
    """Price width of one aggregated level when a venue rounds prices to n significant figures."""
    return 10.0 ** (math.floor(math.log10(price)) - n_sig_figs + 1)


def extend_side(prices, sizes, agg_prices, agg_sizes, step: float, is_bid: bool):
    """Append the part of an aggregated book side that lies beyond a finer book's last level.

    Aggregated levels are labelled with the edge of their bucket farthest from the mid (bids
    round down: bucket [p, p + step); asks round up: bucket (p - step, p]), which is how
    Hyperliquid's nSigFigs books behave. A bucket straddling the finer book's last level
    contributes only what the finer book did not already count, placed at its label price (the
    far end of its range, so depth within N bps is never overstated). Order of the inputs does
    not matter; the result is unsorted.
    """
    prices = np.asarray(prices, dtype=np.float64)
    sizes = np.asarray(sizes, dtype=np.float64)
    agg_prices = np.asarray(agg_prices, dtype=np.float64)
    agg_sizes = np.asarray(agg_sizes, dtype=np.float64)
    if len(prices) == 0 or len(agg_prices) == 0:
        return prices, sizes
    edge = prices.min() if is_bid else prices.max()
    out_p, out_s = [prices], [sizes]
    tol = step * 1e-9
    for p, size in zip(agg_prices, agg_sizes):
        if is_bid:
            if p >= edge - tol:
                continue
            inside = (prices >= p - tol) & (prices < p + step - tol)
        else:
            if p <= edge + tol:
                continue
            inside = (prices > p - step + tol) & (prices <= p + tol)
        remainder = size - sizes[inside].sum()
        if remainder > 0:
            out_p.append(np.array([p]))
            out_s.append(np.array([remainder]))
    return np.concatenate(out_p), np.concatenate(out_s)


class DeepBooks:
    """Latest aggregated books per (symbol, n_sig_figs), shared between feeds.

    One feed per aggregation level writes here; the liquidity callback of the raw book reads
    through `extend`, which appends each coarser book beyond what the finer ones cover. Entries
    older than max_age_seconds are ignored, so a stalled subscription degrades to the raw book.
    """

    def __init__(self, max_age_seconds: float = 30.0, clock: Callable = time.monotonic):
        self._max_age = max_age_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._books: Dict[tuple, tuple] = {}
        self._receipts: Dict[tuple, float] = {}

    def update(
        self, symbol, n_sig_figs, bid_prices, bid_sizes, ask_prices, ask_sizes, receipt=None
    ):
        with self._lock:
            self._books[(symbol, n_sig_figs)] = (
                self._clock(),
                (bid_prices, bid_sizes, ask_prices, ask_sizes),
            )
            if receipt is not None:
                self._receipts[(symbol, n_sig_figs)] = receipt
            else:  # a receipt of an older book must not describe this one
                self._receipts.pop((symbol, n_sig_figs), None)

    def newest_receipt(self, symbol):
        """Receipt time (epoch s) of the newest fresh aggregated book of `symbol`, or None:
        what `extend` adds is as recent as this."""
        with self._lock:
            now = self._clock()
            found = [
                self._receipts[key]
                for key, (stamp, _) in self._books.items()
                if key[0] == symbol and key in self._receipts and now - stamp <= self._max_age
            ]
        return max(found) if found else None

    def extend(self, symbol, bid_prices, bid_sizes, ask_prices, ask_sizes):
        """The raw book with every fresh aggregated book appended beyond its edge (finest first)."""
        return self.extend_with_receipt(symbol, bid_prices, bid_sizes, ask_prices, ask_sizes)[:4]

    def extend_with_receipt(self, symbol, bid_prices, bid_sizes, ask_prices, ask_sizes):
        """`extend` plus the newest receipt time (epoch s, None if none was given) of the
        aggregated books it appended, read under the same lock as the books: an update
        arriving in between cannot make the receipt newer than the data."""
        with self._lock:
            now = self._clock()
            levels = [
                (n, entry, self._receipts.get((sym, n)))
                for (sym, n), entry in self._books.items()
                if sym == symbol and now - entry[0] <= self._max_age
            ]
        used = [r for _, _, r in levels if r is not None]
        receipt = max(used) if used else None
        for n_sig_figs, (stamp, (bp, bs, ap, a_s)), _ in sorted(
            levels, key=lambda x: x[0], reverse=True
        ):
            mid_price = (np.max(bid_prices) + np.min(ask_prices)) / 2.0
            step = bucket_step(mid_price, n_sig_figs)
            bid_prices, bid_sizes = extend_side(bid_prices, bid_sizes, bp, bs, step, is_bid=True)
            ask_prices, ask_sizes = extend_side(ask_prices, ask_sizes, ap, a_s, step, is_bid=False)
        return bid_prices, bid_sizes, ask_prices, ask_sizes, receipt


def compute_liquidity(
    bid_prices, bid_sizes, ask_prices, ask_sizes, bps=DEPTH_BPS, notionals=SLIPPAGE_NOTIONALS
):
    """Spread, depth within N bps and slippage for a book, or None for an empty/crossed book.

    Sizes are base coin (so price * size is USD for linear and inverse contracts alike). Levels
    may arrive in any order; they are sorted best-first here. Depth buckets are cumulative and
    lower bounds when `*_reach_bps` is smaller than the bucket (the feed published too little
    book); a slippage of None means the visible book cannot fill that notional.
    """
    bid_prices = np.asarray(bid_prices, dtype=np.float64)
    bid_sizes = np.asarray(bid_sizes, dtype=np.float64)
    ask_prices = np.asarray(ask_prices, dtype=np.float64)
    ask_sizes = np.asarray(ask_sizes, dtype=np.float64)
    bid_live, ask_live = bid_sizes > 0, ask_sizes > 0
    bid_prices, bid_sizes = bid_prices[bid_live], bid_sizes[bid_live]
    ask_prices, ask_sizes = ask_prices[ask_live], ask_sizes[ask_live]
    if len(bid_prices) == 0 or len(ask_prices) == 0:
        return None

    order = np.argsort(-bid_prices)
    bid_prices, bid_sizes = bid_prices[order], bid_sizes[order]
    order = np.argsort(ask_prices)
    ask_prices, ask_sizes = ask_prices[order], ask_sizes[order]

    best_bid, best_ask = float(bid_prices[0]), float(ask_prices[0])
    if best_bid >= best_ask or best_bid <= 0:
        return None  # crossed or broken book: not a meaningful snapshot
    mid = (best_bid + best_ask) / 2.0

    bid_distance = (mid - bid_prices) / mid * 1e4  # bps, ascending along the book
    ask_distance = (ask_prices - mid) / mid * 1e4
    bid_cumulative = np.cumsum(bid_prices * bid_sizes)
    ask_cumulative = np.cumsum(ask_prices * ask_sizes)

    out = {
        "mid": mid,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread_bps": (best_ask - best_bid) / mid * 1e4,
        "bid_levels": int(len(bid_prices)),
        "ask_levels": int(len(ask_prices)),
        "bid_reach_bps": float(bid_distance[-1]),
        "ask_reach_bps": float(ask_distance[-1]),
    }
    for n in bps:
        kb = int(np.searchsorted(bid_distance, n, side="right"))
        ka = int(np.searchsorted(ask_distance, n, side="right"))
        out[f"bid_usd_{n}bp"] = float(bid_cumulative[kb - 1]) if kb else 0.0
        out[f"ask_usd_{n}bp"] = float(ask_cumulative[ka - 1]) if ka else 0.0
    for n in notionals:
        label = notional_label(n)
        buy = _walk(ask_prices, ask_sizes, n)
        sell = _walk(bid_prices, bid_sizes, n)
        # plain floats: the QuestDB SDK rejects numpy scalar types
        out[f"buy_slip_bps_{label}"] = None if buy is None else float((buy - mid) / mid * 1e4)
        out[f"sell_slip_bps_{label}"] = None if sell is None else float((mid - sell) / mid * 1e4)
    return out
