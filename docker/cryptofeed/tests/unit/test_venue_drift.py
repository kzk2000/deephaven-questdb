"""The venue / symbol lists restated outside the ingest must not drift from `perps.VENUES` and
feeds.yaml. The notebooks and scripts run in other containers (no cryptofeed src there), so the
lists are duplicated on purpose and compared here. A list that is a documented subset says so."""

import ast
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "docker" / "cryptofeed"))
sys.path.insert(0, str(REPO / "docker" / "cryptofeed" / "src"))
sys.path.insert(0, str(REPO / "data" / "deephaven" / "notebooks" / "lib"))
sys.path.insert(0, str(REPO / "scripts"))

import crossarb_lib  # noqa: E402
import health_check  # noqa: E402
import perps  # noqa: E402
import perps_dash_lib  # noqa: E402
from src.ingest.config import load  # noqa: E402

PERP_EXCHANGES = {key.upper() for key in perps.VENUES}  # value of the `exchange` column


def _stored(venue_key):
    v = perps.VENUES[venue_key]
    return {v.stored_symbol(s) for s in v.symbols}


def _feeds():
    return load(str(REPO / "docker" / "cryptofeed" / "feeds.yaml"))["venues"]


def _literal(path, name):
    """Value of a top-level `NAME = <literal>` of a notebook (not importable here)."""
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {path}")


def test_health_check_perps_venues_equal_perps_venues():
    assert set(health_check.PERPS_VENUES) == PERP_EXCHANGES


def test_perps_dash_lib_venues_are_the_perps_venues():
    # same venues; symbols are a documented subset: BTC / ETH only (SOL is not shown)
    assert {v.exchange for v in perps_dash_lib.VENUES} == PERP_EXCHANGES
    for v in perps_dash_lib.VENUES:
        stored = _stored(v.exchange.lower())
        assert set(v.symbols) <= stored, (v.exchange, set(v.symbols) - stored)
        assert {s.split("-")[0] for s in v.symbols} <= set(perps_dash_lib.ASSETS)


def test_perps_dash_lib_lists_every_btc_eth_symbol_of_a_venue():
    for v in perps_dash_lib.VENUES:
        wanted = {
            s for s in _stored(v.exchange.lower()) if s.split("-")[0] in perps_dash_lib.ASSETS
        }
        assert set(v.symbols) == wanted, v.exchange


def test_crossarb_perp_venues_are_the_perps_venues():
    assert set(crossarb_lib.LINEAR_PERP_VENUES) == PERP_EXCHANGES
    for exchange, (quote, _label) in crossarb_lib.LINEAR_PERP_VENUES.items():
        stored = _stored(exchange.lower())
        for asset in crossarb_lib.UNDERLYINGS:
            assert f"{asset}-{quote}-PERP" in stored, (exchange, asset, quote)


def test_crossarb_labelled_venues_are_perps_plus_spot():
    spot = {v["exchange"] for v in _feeds()}
    assert set(crossarb_lib.VENUES) == PERP_EXCHANGES | spot


def test_trades_chart_live_lists_are_feeds_yaml_subsets():
    path = REPO / "data" / "deephaven" / "notebooks" / "trades_chart_live.py"
    exchanges, symbols = _literal(path, "EXCHANGES"), _literal(path, "SYMBOLS")
    feeds = {v["exchange"]: set(v["symbols"]) for v in _feeds()}
    assert set(exchanges) == set(feeds)
    for sym in symbols:
        assert any(sym in s for s in feeds.values()), sym
