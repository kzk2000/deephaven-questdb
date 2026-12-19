"""
Unit tests for crossarb_lib (edge math, fees, staleness, episode detection). No server.
"""

import sys
from pathlib import Path

import pytest

notebooks = Path(__file__).parent.parent.parent.parent.parent / "data" / "deephaven" / "notebooks"
sys.path.insert(0, str(notebooks / "lib"))

import crossarb_lib as lib  # noqa: E402

S = 1_000_000_000


def test_gross_and_net_edge():
    # buy 100.00, sell 100.10: +10 bps gross
    assert lib.gross_edge_bps(100.0, 100.10) == pytest.approx(10.0)
    assert lib.net_edge_bps(100.0, 100.10, 0, 0) == pytest.approx(10.0, rel=1e-9)
    # 2 bps taker each side: ~ -4 bps off the edge (exact: fee on cost and on proceeds)
    net = lib.net_edge_bps(100.0, 100.10, 2.0, 2.0)
    assert net == pytest.approx((100.10 * 0.9998 - 100.0 * 1.0002) / (100.0 * 1.0002) * 1e4)
    assert 5.9 < net < 6.1
    # negative when the book is not crossed
    assert lib.net_edge_bps(100.1, 100.0, 0, 0) < 0


def test_profit_uses_size_and_fees():
    p = lib.profit_usd(100.0, 100.10, 2.0, 2.0, 2.0)
    assert p == pytest.approx(2.0 * (100.10 * 0.9998 - 100.0 * 1.0002))
    assert lib.profit_usd(100.0, 100.10, 0.0, 0, 0) == 0.0


def test_staleness():
    assert not lib.is_stale(0.1, 1.9, 2.0)
    assert lib.is_stale(0.1, 2.1, 2.0)
    assert lib.is_stale(2.1, 0.1, 2.0)
    assert lib.is_stale(None, 0.1, 2.0)
    assert lib.is_stale(float("nan"), 0.1, 2.0)


def test_pair_metrics_stale_never_open():
    kw = dict(fee_buy_bps=0, fee_sell_bps=0, stale_s=2.0, threshold=0.0)
    fresh = lib.pair_metrics(100.0, 1.0, 100.1, 3.0, 0.1, 0.1, **kw)
    assert fresh["open"] and fresh["size"] == 1.0 and fresh["size_usd"] == 100.0
    stale = lib.pair_metrics(100.0, 1.0, 100.1, 3.0, 0.1, 5.0, **kw)
    assert stale["stale"] and not stale["open"] and stale["net_bps"] > 0
    assert lib.pair_metrics(None, 1, 100.0, 1, 0, 0, **kw) is None
    assert lib.pair_metrics(0.0, 1, 100.0, 1, 0, 0, **kw) is None
    # threshold: 10 bps edge is not an opportunity above a 15 bps threshold
    hi = lib.pair_metrics(100.0, 1.0, 100.1, 1.0, 0, 0, 0, 0, 2.0, 15.0)
    assert not hi["open"]
    # a zero size is not executable
    assert not lib.pair_metrics(100.0, 0.0, 100.1, 1.0, 0, 0, 0, 0, 2.0, 0.0)["open"]


def test_presets_and_expressions():
    fees = lib.preset_fees("Pro", ["Kraken", "Nowhere"])
    assert fees["Kraken"] == 2.0 and fees["Nowhere"] == lib.FALLBACK_FEE_BPS
    assert set(lib.preset_fees("Zero", ["A", "B"]).values()) == {0.0}
    assert lib.venue_label("BINANCE_FUTURES") == "Binance"
    assert lib.venue_label("SOME_NEW") == "Some New"
    expr = lib.fee_expr("BuyEx", {"Kraken": 4.0, "Bitstamp": 3.0})
    assert expr == "BuyEx == `Kraken` ? 4.0 : (BuyEx == `Bitstamp` ? 3.0 : (2.0))"
    cols = lib.pair_columns_expr(2.0, 0.5, {"Kraken": 4.0})
    assert any(c.startswith("NetBps =") for c in cols)
    assert "Stale = Age > 2.0" in cols and "Open = !Stale && NetBps > 0.5 && Size > 0" in cols


def test_pair_columns_dyn_matches_static_names():
    static = lib.pair_columns_expr(2.0, 0.5, {"A": 1.0})
    dyn = lib.pair_columns_dyn()
    assert [c.split(" =")[0] for c in dyn] == [c.split(" =")[0] for c in static]
    assert "Stale = Age > StaleS" in dyn and "Open = !Stale && NetBps > ThrBps && Size > 0" in dyn
    assert "FeeBuy = isNull(FeeBuyJ) ? 2.0 : FeeBuyJ" in dyn


def test_formatting():
    assert lib.fmt_bps(1.234) == "+1.23" and lib.fmt_bps(None) == "-"
    assert lib.fmt_usd(-1234.5) == "-$1,234.50" and lib.fmt_usd(3) == "$3.00"
    assert lib.fmt_age(0.25) == "250 ms" and lib.fmt_age(3.14) == "3.1 s"
    assert lib.fmt_age(-0.04) == "0 ms"  # clock skew never shows a negative age


def test_age_clamped_and_cross_quote():
    cols = lib.pair_columns_expr(2.0, 0.5, {})
    assert "Age = max(0.0, max(AgeBuy, AgeSell))" in cols
    assert lib.is_cross_quote("Deribit (USDC)", "OKX (USDT)")
    assert lib.is_cross_quote("Bybit (USDT)", "Hyperliquid (USDC)")
    assert not lib.is_cross_quote("Deribit (USDC)", "Hyperliquid (USDC)")
    assert not lib.is_cross_quote("OKX (USDT)", "Binance (USDT)")
    assert not lib.is_cross_quote("Nowhere", "OKX (USDT)")
    expr = lib.cross_quote_expr("Buy", "Sell")
    assert "Buy == `Deribit (USDC)` ? `USDC`" in expr and "Sell == `OKX (USDT)` ? `USDT`" in expr


def _tracker(**kw):
    events = []
    t = lib.EpisodeTracker(
        emit=lambda e: events.append((e.status, e.id, e.peak_net_bps, e.end_ns)),
        fees={"A": 0.0, "B": 0.0},
        stale_s=2.0,
        threshold_bps=1.0,
        emit_every_s=0.0,
        **kw,
    )
    return t, events


def test_episode_open_peak_close():
    t, ev = _tracker()
    # A: bid 99.9 ask 100.0; B: bid 100.0 ask 100.1 -> no arb either way
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 2.0, 0, 0)
    t.on_quote("X", "B", 100.0, 3.0, 100.1, 1.0, 0, 0)
    assert not t.open and not ev
    # B bid rises to 100.2: buy A@100.0 sell B@100.2 = 20 bps
    t.on_quote("X", "B", 100.2, 3.0, 100.3, 1.0, 1 * S, 1 * S)
    assert len(t.open) == 1 and ev[-1][0] == "OPEN"
    ep = t.episodes[0]
    assert (ep.buy, ep.sell, ep.symbol) == ("A", "B", "X")
    assert ep.peak_net_bps == pytest.approx(20.0)
    assert ep.best_size == 2.0 and ep.best_profit_usd == pytest.approx(0.4)
    # edge grows to 30 bps then shrinks to 0.5 bps (below the 1 bp threshold): closes
    t.on_quote("X", "B", 100.3, 3.0, 100.4, 1.0, 2 * S, 2 * S)
    assert ep.peak_net_bps == pytest.approx(30.0)
    t.on_quote("X", "B", 100.05, 3.0, 100.4, 1.0, 3 * S, 3 * S)
    assert not t.open and ep.status == "CLOSED"
    assert ep.end_ns == 3 * S and ep.duration_s == 2.0
    assert ev[-1][0] == "CLOSED"
    # peak is kept, the next crossing is a new episode (A's quote is refreshed first)
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 2.0, 4 * S, 4 * S)
    t.on_quote("X", "B", 100.2, 1.0, 100.4, 1.0, 4 * S, 4 * S)
    assert len(t.episodes) == 2 and t.episodes[1].id == 2


def test_episode_closes_when_a_leg_goes_stale():
    t, _ = _tracker()
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 1.0, 0, 0)
    t.on_quote("X", "B", 100.2, 1.0, 100.3, 1.0, 0, 0)
    assert len(t.open) == 1
    t.sweep(1 * S)  # both legs 1 s old: still fresh
    assert len(t.open) == 1
    t.sweep(3 * S)  # nothing updated for 3 s > 2 s: the "arb" is a stale artefact
    assert not t.open and t.episodes[0].end_ns == 3 * S
    # a late quote on one leg alone does not reopen it (the other leg is stale)
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 1.0, 3 * S, 3 * S)
    assert not t.open


def test_stale_pair_never_opens():
    t, _ = _tracker()
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 1.0, 0, 0)
    # B's quote is already 5 s old when it is seen
    t.on_quote("X", "B", 100.2, 1.0, 100.3, 1.0, 0, 5 * S)
    assert not t.open and not t.episodes


def test_fees_and_symbols_are_separate():
    t, _ = _tracker()
    t.set_params(fees={"A": 5.0, "B": 5.0})  # 10 bps round trip eats a 8 bps gross edge
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 1.0, 0, 0)
    t.on_quote("X", "B", 100.08, 1.0, 100.2, 1.0, 0, 0)
    assert not t.episodes
    t.set_params(fees={"A": 0.0, "B": 0.0})
    t.on_quote("X", "B", 100.08, 1.0, 100.2, 1.0, S // 10, S // 10)
    assert len(t.episodes) == 1
    # the same venues on another symbol are not compared with X
    t.on_quote("Y", "A", 500.0, 1.0, 501.0, 1.0, 0, S // 10)
    assert len(t.episodes) == 1 and all(e.symbol == "X" for e in t.episodes)
    assert t.stats()["count"] == 1


def _flip(t, t0_ns, n):
    """n open/close cycles of one pair, 1 s apart; returns the next free time."""
    now = t0_ns
    for _ in range(n):
        t.on_quote("X", "A", 99.9, 1.0, 100.0, 1.0, now, now)  # keep A fresh
        t.on_quote("X", "B", 100.2, 1.0, 100.3, 1.0, now, now)  # 20 bps: opens
        now += S
        t.on_quote("X", "B", 99.9, 1.0, 100.0, 1.0, now, now)  # closes
        now += S
    return now


def test_closed_episodes_are_bounded_by_count():
    t, _ = _tracker(keep_episodes=5, keep_hours=24)
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 1.0, 0, 0)
    _flip(t, S, 20)
    assert len(t.closed) == 5 and not t.open
    assert [e.id for e in t.episodes] == [16, 17, 18, 19, 20]  # the newest survive, ids go on
    assert t.stats()["count"] == 5


def test_closed_episodes_are_bounded_by_age_and_open_ones_stay():
    t, _ = _tracker(keep_episodes=1000, keep_hours=1)
    t.on_quote("X", "A", 99.9, 1.0, 100.0, 1.0, 0, 0)
    now = _flip(t, S, 3)
    assert len(t.closed) == 3
    t.on_quote("X", "B", 100.2, 1.0, 100.3, 1.0, now, now)  # opens a 4th
    t.sweep(now + 2 * 3600 * S)  # two hours later: closed ones age out, the stale open one closes
    assert not t.open and len(t.closed) == 1 and t.closed[0].id == 4
    t.sweep(now + 4 * 3600 * S)
    assert not t.closed


def test_perp_membership_linear_only():
    assert lib.perp_membership("DERIBIT", "BTC-USDC-PERP") == ("BTC", "Deribit (USDC)")
    assert lib.perp_membership("OKX", "ETH-USDT-PERP") == ("ETH", "OKX (USDT)")
    assert lib.perp_membership("BINANCE_FUTURES", "SOL-USDT-PERP") == ("SOL", "Binance (USDT)")
    assert lib.perp_membership("BYBIT", "BTC-USDT-PERP") == ("BTC", "Bybit (USDT)")
    assert lib.perp_membership("HYPERLIQUID", "ETH-USDC-PERP") == ("ETH", "Hyperliquid (USDC)")


def test_book_symbols_match_bbo_symbols():
    syms = lib.book_symbols()
    assert syms == lib.bbo_symbols() and "BTC-USDC-PERP" in syms and "BTC-USD" not in syms


def test_perp_membership_excludes_others():
    # inverse, wrong quote for the venue, other venues, spot, other underlyings
    assert lib.perp_membership("DERIBIT", "BTC-USD-PERP") is None
    assert lib.perp_membership("DERIBIT", "BTC-USDT-PERP") is None
    assert lib.perp_membership("BYBIT", "BTC-USDC-PERP") is None
    assert lib.perp_membership("OKX", "BTC-USD-PERP") is None
    assert lib.perp_membership("HYPERLIQUID", "BTC-USD-PERP") is None  # inverse naming
    assert lib.perp_membership("HYPERLIQUID", "BTC-USDT-PERP") is None
    assert lib.perp_membership("KRAKEN", "BTC-USD") is None
    assert lib.perp_membership("OKX", "AVAX-USDT-PERP") is None


def test_membership_rows_cover_five_venues_three_underlyings():
    rows = lib.membership_rows()
    assert len(rows) == 15
    assert {r[2] for r in rows} == {"BTC", "ETH", "SOL"}
    assert {r[3] for r in rows} == set(lib.perp_labels())
    assert ("Binance", "ETH-USDT-PERP", "ETH", "Binance (USDT)") in rows
    assert ("Deribit", "SOL-USDC-PERP", "SOL", "Deribit (USDC)") in rows


def test_perp_fees_and_order():
    for preset in ("Retail", "Pro"):
        for label in lib.perp_labels():
            assert label in lib.fee_presets()[preset]
    assert lib.preset_fees("Pro", ["Bybit (USDT)"])["Bybit (USDT)"] == 2.0
    assert lib.venue_order(list(reversed(lib.perp_labels()))) == list(lib.perp_labels())
    assert lib.perp_labels()[-1] == "Hyperliquid (USDC)"


# --- presentation logic ---------------------------------------------------------------------


def test_finite_and_rows_of_and_table_px():
    assert lib.finite("1.5") == 1.5
    assert lib.finite(None) is None and lib.finite(float("nan")) is None
    assert lib.finite(float("inf")) is None and lib.finite(-1.797e308) is None
    assert lib.rows_of(None) == [] and lib.rows_of({}) == []
    assert lib.rows_of({"a": [1, 2], "b": [3, 4]}) == [{"a": 1, "b": 3}, {"a": 2, "b": 4}]
    assert lib.table_px(3) == f"{3 * lib.ROW_PX + lib.TABLE_PAD_PX}px"


def test_best_level_expr():
    e = lib.best_level_expr("bids", 1)
    assert e.endswith("((double[][])bids)[1][0]") and "NULL_DOUBLE" in e


def _cell(status, net=3.0):
    return {"NetBps": net, "GrossBps": 8.0, "SizeUsd": 1000.0, "Age": 0.2, "Status": status}


def test_cell_style_statuses():
    assert lib.cell_style(None, 0.5)[0] == ""
    assert lib.cell_style(_cell("OPEN", float("nan")), 0.5)[:3] == ("-", "", lib.MUTED)
    assert lib.cell_style(_cell("OPEN"), 0.5)[2] == lib.UP
    assert lib.cell_style(_cell("GROSS"), 0.5)[2] == lib.WARN
    assert lib.cell_style(_cell("NONE", -4.0), 0.5)[2] == lib.DOWN
    main, sub, color, bg, glow = lib.cell_style(_cell("STALE"), 0.5)
    assert sub.startswith("stale (") and color == lib.MUTED and glow == "none"
    # stronger edge -> stronger fill, capped at 10 bp above the threshold
    assert lib.cell_style(_cell("OPEN", 20.0), 0.5)[3] == "rgba(34,197,94,0.75)"


def test_kpi_summary():
    def r(buy, sell, net, stale=False, open_=False, gross=1.0):
        return {
            "BuyEx": buy, "SellEx": sell, "NetBps": net, "GrossBps": gross,
            "Stale": stale, "Open": open_, "Pair": f"{buy} > {sell}",
        }  # fmt: skip

    rows = [
        r("OKX (USDT)", "Bybit (USDT)", 2.0, open_=True),
        r("Deribit (USDC)", "OKX (USDT)", 3.0, open_=True),
        r("a", "b", 9.0, stale=True),
    ]
    k = lib.kpi_summary(rows, [{"NetBps": 4.0}], [{"N": 7, "TotalProfit": 12.5}], 0.5)
    assert (
        k["n_live"] == 2
        and k["n_in_money"] == 2
        and k["best"]["Pair"] == "Deribit (USDC) > OKX (USDT)"
    )
    assert k["best_color"] == lib.UP and k["mx_net"] == 4.0 and k["n_episodes"] == 7
    assert k["profit"] == 12.5 and k["best_basis"] is True and k["n_basis"] == 1
    empty = lib.kpi_summary([], [], [], 0.5)
    assert empty["best"] is None and empty["n_episodes"] == 0 and empty["profit"] == 0.0


def _board(buy, sell, net, status="OPEN", **kw):
    r = {
        "BuyEx": buy, "SellEx": sell, "Pair": f"{buy} > {sell}", "NetBps": net, "GrossBps": net + 4,
        "SizeUsd": 5000.0, "Age": 0.1, "Status": status, "Stale": status == "STALE",
        "Open": status == "OPEN", "ThrBps": 0.5, "MaxPair": "OKX (USDT) > Bybit (USDT)",
        "MaxNet": 6.0, "N": 3, "TotalProfit": 42.0,
    }  # fmt: skip
    r.update(kw)
    return r


def _cols(rows):
    return {c: [r[c] for r in rows] for c in rows[0]} if rows else {}


def test_row_cache_applies_listener_updates():
    np = pytest.importorskip("numpy")
    cache = lib.RowCache()
    a, b = _board("OKX (USDT)", "Bybit (USDT)", 1.0), _board("Bybit (USDT)", "OKX (USDT)", -2.0)
    cache.apply(added=_cols([a, b]))
    assert len(cache.values()) == 2
    # a modified row whose key changed: the previous key goes away
    c = _board("Deribit (USDC)", "OKX (USDT)", 3.0)
    cache.apply(modified=_cols([c]), modified_prev=_cols([b]))
    assert {(r["BuyEx"], r["SellEx"]) for r in cache.values()} == {
        ("OKX (USDT)", "Bybit (USDT)"),
        ("Deribit (USDC)", "OKX (USDT)"),
    }
    cache.apply(removed=_cols([a]))
    assert [r["NetBps"] for r in cache.values()] == [3.0]
    # numpy columns (as TableUpdate gives them) become plain Python values
    cache.apply(modified={k: np.array(v) for k, v in _cols([c]).items()})
    v = cache.values()[0]
    assert type(v["NetBps"]) is float and type(v["Stale"]) is bool and type(v["N"]) is int


def test_live_model_text_and_change_detection():
    rows = [
        _board("OKX (USDT)", "Bybit (USDT)", 2.0),
        _board("Bybit (USDT)", "OKX (USDT)", -3.0, status="-"),
    ]
    tiles, venues, cells = lib.live_model(rows)
    assert tiles[0][:3] == ("Best live net edge", "+2.00 bp", "OKX (USDT) > Bybit (USDT)")
    assert tiles[0][3] == lib.UP  # 2.0 > ThrBps 0.5
    assert tiles[1][1] == "1 / 2" and "net > 0.50 bp" in tiles[1][2]
    assert tiles[2][1] == "+6.00 bp" and tiles[3][1] == "3" and "$42" in tiles[3][2]
    assert venues == ("OKX (USDT)", "Bybit (USDT)") and len(cells) == 2
    assert cells[0][:3] == ("OKX (USDT)", "Bybit (USDT)", "+2.00") and cells[0][-1] is False
    # same display -> equal model (no render); a changed edge -> different model
    same = [dict(r, Age=0.15) for r in rows]
    assert lib.live_model(same) == (tiles, venues, cells)
    assert lib.live_model([dict(rows[0], NetBps=2.5), rows[1]]) != (tiles, venues, cells)
    # nulls from the joins (no history yet, no episodes) and no rows at all
    null = [dict(r, MaxNet=-1.7976931348623157e308, MaxPair=None, N=-(2**63)) for r in rows]
    t = lib.live_model(null)[0]
    assert t[2][1:3] == ("-", "fresh quotes only") and t[3][1] == "0"
    empty = lib.live_model([], 0.5)
    assert empty[0][0][1:3] == ("-", "waiting for quotes") and empty[1] == () and empty[2] == ()


# --- the config drives the compared universe ----------------------------------------------------

import feeds_config  # noqa: E402

_CONFIG = Path(__file__).resolve().parents[4] / "config"


def _cfg(case):
    return feeds_config.load(_CONFIG / "testdata" / "valid" / case, _CONFIG / "exchanges")


def test_universe_of_the_shipped_config():
    assert lib.underlyings() == ("BTC", "ETH", "SOL")
    assert lib.basis_label() == "USDC/USDT"
    assert lib.perp_note().startswith("USDC venues (Deribit, Hyperliquid) vs USDT venues")
    assert lib.label_expr("exchange").count("?") == 8
    assert lib.preset_fees("Retail", ["Coinbase", "Deribit (USDC)"]) == {
        "Coinbase": 5.0,
        "Deribit (USDC)": 5.0,
    }


def test_a_new_ticker_joins_the_board_and_a_removed_exchange_leaves_it():
    extra = _cfg("extra_ticker")
    assert lib.underlyings(extra) == ("BTC", "ETH", "SOL", "DOGE")
    assert ("OKX", "DOGE-USDT-PERP") not in {(r[0], r[1]) for r in lib.membership_rows(extra)}
    assert ("Binance", "DOGE-USDT-PERP", "DOGE", "Binance (USDT)") in lib.membership_rows(extra)
    fewer = _cfg("fewer_exchanges")
    assert "OKX (USDT)" not in lib.perp_labels(fewer)
    assert lib.perp_membership("OKX", "BTC-USDT-PERP", fewer) is None
    assert lib.perp_labels(fewer) == (
        "Deribit (USDC)",
        "Binance (USDT)",
        "Bybit (USDT)",
        "Hyperliquid (USDC)",
    )
