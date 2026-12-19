"""Writes liquidity.json: books and the perps_liquidity metrics the reference code (tests/reference/liquidity.py
and the size conversion in tests/reference/perps.py) computes for them.
The Rust port in src/derive/liquidity.rs must reproduce them (tests/liquidity_golden.rs).

Run from the repo root, Python >= 3.12 with numpy (no container):
  uv run --no-project --with numpy==2.5.5 python -I docker/ingest/tests/golden/make_liquidity_golden.py \
      tests/reference docker/ingest/tests/golden/liquidity.json
"""

import json
import math
import random
import sys

src, out_path = sys.argv[1], sys.argv[2]
sys.path.insert(0, src)

import liquidity  # noqa: E402
import numpy as np  # noqa: E402
import perps  # noqa: E402

rng = random.Random(20261219)


def fmt(x, decimals):
    return f"{x:.{decimals}f}"


def make_book(mid, tick, levels, size_scale, decimals_p, decimals_s, gap=1):
    bids, asks = [], []
    for i in range(levels):
        bids.append(
            (
                mid - (gap + i * rng.choice([1, 1, 1, 2, 3])) * tick,
                rng.uniform(0.2, 1.8) * size_scale,
            )
        )
        asks.append(
            (
                mid + (gap + i * rng.choice([1, 1, 1, 2, 3])) * tick,
                rng.uniform(0.2, 1.8) * size_scale,
            )
        )
    bids = sorted({round(p, decimals_p): s for p, s in bids}.items(), reverse=True)
    asks = sorted({round(p, decimals_p): s for p, s in asks}.items())

    def to_text(side):
        return [[fmt(p, decimals_p), fmt(s, decimals_s)] for p, s in side]

    return to_text(bids), to_text(asks)


def shuffled(side):
    side = list(side)
    rng.shuffle(side)
    return side


def floats(side):
    return np.array([float(p) for p, _ in side]), np.array([float(s) for _, s in side])


def aggregate(deep_bids, deep_asks, step, decimals_p):
    """What a venue's nSigFigs book looks like: buckets labelled at their far edge, 20 per side."""
    b, a = {}, {}
    for p, s in deep_bids:
        label = math.floor(float(p) / step + 1e-9) * step
        b[round(label, decimals_p)] = b.get(round(label, decimals_p), 0.0) + float(s)
    for p, s in deep_asks:
        label = math.ceil(float(p) / step - 1e-9) * step
        a[round(label, decimals_p)] = a.get(round(label, decimals_p), 0.0) + float(s)
    bids = sorted(b.items(), reverse=True)[:20]
    asks = sorted(a.items())[:20]
    return (
        [[fmt(p, decimals_p), fmt(s, 4)] for p, s in bids],
        [[fmt(p, decimals_p), fmt(s, 4)] for p, s in asks],
    )


def metrics_for(spec, bids, asks, aggregated):
    """liquidity_callback's computation, without the throttle and the writer."""
    bid_prices, bid_sizes = floats(bids)
    ask_prices, ask_sizes = floats(asks)
    raw_reach = None
    if aggregated and len(bid_prices) and len(ask_prices):
        deep = liquidity.DeepBooks(max_age_seconds=30.0, clock=lambda: 0.0)
        for n, (ab, aa) in aggregated.items():
            abp, abs_ = floats(ab)
            aap, aas = floats(aa)
            deep.update("X", int(n), abp, abs_, aap, aas, receipt=1.0)
        raw_reach = (float(bid_prices.min()), float(ask_prices.max()))
        bid_prices, bid_sizes, ask_prices, ask_sizes, _ = deep.extend_with_receipt(
            "X", bid_prices, bid_sizes, ask_prices, ask_sizes
        )
    metrics = liquidity.compute_liquidity(
        bid_prices,
        spec.to_base_array(bid_prices, bid_sizes),
        ask_prices,
        spec.to_base_array(ask_prices, ask_sizes),
    )
    if metrics is None:
        return None
    if raw_reach is not None:
        mid = metrics["mid"]
        metrics["bid_reach_bps"] = (mid - raw_reach[0]) / mid * 1e4
        metrics["ask_reach_bps"] = (raw_reach[1] - mid) / mid * 1e4
    return metrics


cases = []


def add(name, spec, bids, asks, aggregated=None):
    metrics = metrics_for(spec, bids, asks, aggregated)
    cases.append(
        {
            "name": name,
            "inverse": spec.kind == "inverse",
            "multiplier": spec.multiplier,
            "bids": bids,
            "asks": asks,
            "aggregated": {
                str(n): {"bids": b, "asks": a} for n, (b, a) in (aggregated or {}).items()
            },
            "expected": metrics,
        }
    )


base = perps.SizeSpec("base", 1.0, "BASE")
inverse_usd = perps.SizeSpec("inverse", 1.0, "USD")
okx_btc = perps.SizeSpec("base", 0.01, "CONTRACTS")
okx_inverse = perps.SizeSpec("inverse", 100.0, "CONTRACTS")

for i in range(6):
    b, a = make_book(65000.5 + i, 0.5, 400, 0.4, 1, 4)
    add(f"btc_linear_400_{i}", base, shuffled(b) if i % 2 else b, a)
for i in range(3):
    b, a = make_book(3500.25, 0.05, 60, 12.0, 2, 3)
    add(f"eth_linear_60_{i}", base, b, a)
b, a = make_book(65000.5, 0.5, 40, 80000.0, 1, 0)
add("btc_inverse_usd_sizes", inverse_usd, b, a)
b, a = make_book(65000.5, 0.5, 40, 300.0, 1, 0)
add("okx_btc_contracts", okx_btc, b, a)
b, a = make_book(65000.5, 0.5, 40, 3000.0, 1, 0)
add("okx_inverse_contracts", okx_inverse, b, a)
b, a = make_book(0.0001234, 0.0000001, 80, 5_000_000.0, 7, 0)
add("tiny_price", base, b, a)
b, a = make_book(65000.5, 0.5, 5, 0.001, 1, 4)
add("thin_book_null_slippage", base, b, a)
# zero sizes are ignored, a crossed book and an empty side give no row
b, a = make_book(65000.5, 0.5, 30, 0.4, 1, 4)
b[3][1] = "0.0000"
a[0][1] = "0.0000"
add("zero_sizes", base, b, a)
add("crossed", base, [["101.0", "1.0"]], [["100.0", "1.0"]])
add("empty_ask_side", base, [["100.0", "1.0"]], [])

# Hyperliquid style: 20 raw levels, aggregated books of 4 and 3 significant figures built from a deeper book
for i in range(4):
    mid = 65000.5 + 1000 * i
    deep_b, deep_a = make_book(mid, 0.5, 2500, 0.3, 1, 4)
    raw_b, raw_a = deep_b[:20], deep_a[:20]
    agg = {
        4: aggregate(deep_b, deep_a, 10.0, 1),
        3: aggregate(deep_b, deep_a, 100.0, 1),
    }
    add(f"hyperliquid_agg_{i}", base, raw_b, raw_a, agg)
    add(f"hyperliquid_agg4_only_{i}", base, raw_b, raw_a, {4: agg[4]})

with open(out_path, "w") as f:
    json.dump(
        {"columns": list(liquidity.LIQUIDITY_DOUBLE_COLUMNS), "cases": cases},
        f,
        indent=0,
        sort_keys=False,
    )
print(len(cases), "cases")
