"""config/ against the Python ingest (`perps.VENUES`, docker/cryptofeed/feeds.yaml): while both
exist they must ask for the same venues and symbols. The notebooks and health_check read only the
config, so this is the one place the lists are compared. Delete with the Python ingest."""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "docker" / "cryptofeed"))
sys.path.insert(0, str(REPO / "docker" / "cryptofeed" / "src"))
sys.path.insert(0, str(REPO / "data" / "deephaven" / "notebooks" / "lib"))

import feeds_config  # noqa: E402
import perps  # noqa: E402

CFG = feeds_config.load(REPO / "config")
PERP_EXCHANGES = {key.upper() for key in perps.VENUES}  # value of the `exchange` column


def _stored(venue_key):
    v = perps.VENUES[venue_key]
    return {v.stored_symbol(s) for s in v.symbols}


def test_config_perp_exchanges_are_the_python_perps_venues():
    assert set(CFG.exchange_names("perp")) == PERP_EXCHANGES


def test_config_perp_symbols_are_the_python_perps_symbols():
    for name in CFG.exchange_names("perp"):
        listed = {i.symbol for i in CFG.venue(name).instruments}
        assert listed == _stored(name.lower()), name


def test_config_perp_contract_facts_match_the_python_size_specs():
    for name in CFG.exchange_names("perp"):
        v = perps.VENUES[name.lower()]
        for inst in CFG.venue(name).instruments:
            native = next(s for s in v.symbols if v.stored_symbol(s) == inst.symbol)
            if inst.unit == "CONTRACTS":
                continue  # OKX: ctVal / ctType come from the instrument list at start
            spec = v.specs([native], lambda url: {})[native]
            assert spec.contract_type == inst.contract, (name, inst.symbol)
            assert spec.native_unit == inst.unit, (name, inst.symbol)


def test_hyperliquid_and_binance_bbo_and_liquidity_flags():
    assert CFG.venue("HYPERLIQUID").bbo_conflate_ms == int(
        perps.VENUES["hyperliquid"].bbo_interval * 1000
    )
    assert all(CFG.venue(n).liquidity for n in CFG.exchange_names("perp"))
