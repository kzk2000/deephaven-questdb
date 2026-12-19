"""lib/feeds_config.py: the shipped config, the shared test data (config/testdata, also used by
the Rust loader), the selection rules the dashboards rely on, cache and environment. No server."""

import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
CONFIG = REPO / "config"
TESTDATA = CONFIG / "testdata"
sys.path.insert(0, str(REPO / "data" / "deephaven" / "notebooks" / "lib"))

import feeds_config as fc  # noqa: E402


def case(kind, name):
    d = TESTDATA / kind / name
    return d, (d / "exchanges" if (d / "exchanges").is_dir() else CONFIG / "exchanges")


def names(kind):
    return sorted(p.name for p in (TESTDATA / kind).iterdir() if p.is_dir())


@pytest.fixture(scope="module")
def cfg():
    return fc.load(CONFIG)


# ---- the shipped files and the shared examples --------------------------------------------


def test_shipped_config_loads_all_eight_exchanges(cfg):
    assert cfg.exchange_names() == [
        "COINBASE",
        "BITSTAMP",
        "KRAKEN",
        "DERIBIT",
        "OKX",
        "BINANCE_FUTURES",
        "BYBIT",
        "HYPERLIQUID",
    ]
    for v in cfg.venues:
        assert v.exchange.docs.startswith("https://"), v.name
        assert (CONFIG / "exchanges" / f"{v.name.lower()}.yaml").exists()


@pytest.mark.parametrize("name", names("valid"))
def test_valid_cases_load(name):
    d, x = case("valid", name)
    assert fc.load(d, x).venues


@pytest.mark.parametrize("name", names("invalid"))
def test_invalid_cases_are_rejected_with_the_expected_error(name):
    d, x = case("invalid", name)
    with pytest.raises(fc.ConfigError) as err:
        fc.load(d, x)
    for fragment in (d / "expected_error.txt").read_text().splitlines():
        assert fragment in str(err.value), (fragment, str(err.value))


def test_every_error_names_a_file_and_a_key():
    d, x = case("invalid", "two_errors")
    with pytest.raises(fc.ConfigError) as err:
        fc.load(d, x)
    assert len(err.value.errors) == 3
    assert all(
        e.startswith(("feeds.yaml: ", "exchanges/")) and e.count(": ") >= 2
        for e in err.value.errors
    )


def test_duplicate_yaml_key_and_syntax_error(tmp_path):
    shutil.copytree(CONFIG / "exchanges", tmp_path / "exchanges")
    (tmp_path / "feeds.yaml").write_text("venues: []\nvenues: []\n")
    with pytest.raises(fc.ConfigError, match=r"feeds.yaml: invalid YAML.*duplicate key 'venues'"):
        fc.load(tmp_path)
    (tmp_path / "feeds.yaml").write_text("venues: [\n")
    with pytest.raises(fc.ConfigError, match="feeds.yaml: invalid YAML"):
        fc.load(tmp_path)


def test_missing_file_names_the_file(tmp_path):
    with pytest.raises(fc.ConfigError, match="feeds.yaml: cannot read"):
        fc.load(tmp_path)


# ---- symbol rules --------------------------------------------------------------------------


def test_symbol_rules_give_native_names_and_contract_facts(cfg):
    by = {(i.exchange, i.symbol): i for i in cfg.instruments()}
    assert by["BITSTAMP", "BTC-USD"].native == "btcusd"
    assert by["KRAKEN", "ETH-USD"].native == "ETH/USD"
    deribit = by["DERIBIT", "BTC-USD-PERP"]
    assert (deribit.base, deribit.quote, deribit.contract, deribit.unit) == (
        "BTC",
        "USD",
        "inverse",
        "USD",
    )
    assert by["DERIBIT", "ETH-USDC-PERP"].native == "ETH_USDC-PERPETUAL"
    okx = by["OKX", "BTC-USDT-PERP"]
    assert (okx.native, okx.unit, okx.contract_size) == (
        "BTC-USDT-SWAP",
        "CONTRACTS",
        fc.FROM_INSTRUMENTS,
    )
    assert by["HYPERLIQUID", "SOL-USDC-PERP"].native == "SOL"
    assert by["BYBIT", "ETH-USDC-PERP"].native == "ETHPERP"


def test_a_symbol_override_replaces_the_rule(tmp_path):
    shutil.copytree(CONFIG / "exchanges", tmp_path / "exchanges")
    text = (
        (CONFIG / "feeds.yaml")
        .read_text()
        .replace(
            "      - BTC-USDT-PERP\n      - ETH-USDT-PERP\n      - {symbol: SOL-USDT-PERP, dashboards: [crossarb]}\n    trades: true\n    books: {interval_ms: 0}\n    liquidity: true\n  - exchange: BYBIT",
            "      - {symbol: BTC-USDT-PERP, native: XBTUSDT, contract_size: 2}\n      - ETH-USDT-PERP\n    trades: true\n    books: {interval_ms: 0}\n    liquidity: true\n  - exchange: BYBIT",
        )
    )
    (tmp_path / "feeds.yaml").write_text(text)
    i = fc.load(tmp_path).venue("BINANCE_FUTURES").instruments[0]
    assert (i.native, i.contract_size) == ("XBTUSDT", 2)


# ---- the selection rules of the dashboards --------------------------------------------------


def test_spot_rules(cfg):
    assert cfg.spot_exchanges() == ["COINBASE", "BITSTAMP", "KRAKEN"]
    assert cfg.spot_symbols() == ["BTC-USD", "ETH-USD", "AVAX-USD", "SOL-USD"]
    assert cfg.exchange_names("perp") == [
        "DERIBIT",
        "OKX",
        "BINANCE_FUTURES",
        "BYBIT",
        "HYPERLIQUID",
    ]


def test_perp_assets_need_two_venues_and_the_dashboard_tag(cfg):
    assert cfg.perp_assets("perps") == ["BTC", "ETH"]  # SOL is tagged for crossarb only
    assert cfg.perp_assets("crossarb") == ["BTC", "ETH", "SOL"]
    assert cfg.perp_assets("perps", min_venues=6) == []


def test_crossarb_takes_one_linear_contract_per_exchange_and_base(cfg):
    rows = {(i.exchange, i.base): i.symbol for i in cfg.linear_perp_per_exchange()}
    assert len(rows) == 15
    assert rows["DERIBIT", "BTC"] == "BTC-USDC-PERP"  # Deribit's linear contracts are USDC
    assert rows["BYBIT", "ETH"] == "ETH-USDT-PERP"  # first linear rule: USDT, not Bybit's USDC
    assert rows["HYPERLIQUID", "SOL"] == "SOL-USDC-PERP"
    assert not any(s.endswith("-USD-PERP") for s in rows.values())


def test_adding_a_ticker_and_removing_exchanges_changes_the_selections():
    d, x = case("valid", "extra_ticker")
    extra = fc.load(d, x)
    assert "DOGE-USD" in extra.spot_symbols()
    assert "DOGE" in extra.perp_assets("perps")
    assert "DOGE" in extra.perp_assets("crossarb")
    d, x = case("valid", "fewer_exchanges")
    fewer = fc.load(d, x)
    assert fewer.spot_exchanges() == ["COINBASE", "BITSTAMP"]
    assert "OKX" not in fewer.exchange_names()
    assert {i.exchange for i in fewer.linear_perp_per_exchange()} == {
        "DERIBIT",
        "BINANCE_FUTURES",
        "BYBIT",
        "HYPERLIQUID",
    }


def test_labels_fees_and_freshness(cfg):
    assert cfg.label("BINANCE_FUTURES") == "Binance"
    assert cfg.label("SOME_NEW_VENUE") == "Some New Venue"
    assert cfg.exchange("BYBIT").fees_bps == {"retail": 5.5, "pro": 2.0}
    assert cfg.exchange("HYPERLIQUID").stale_after_s == 30.0
    assert cfg.exchange("DERIBIT").stale_after_s == fc.DEFAULT_STALE_AFTER_S
    limits = cfg.freshness_limits()
    assert limits["trades", "COINBASE"] == 120 and limits["orderbooks", "HYPERLIQUID"] == 90
    assert ("bbo", "BITSTAMP") not in limits and ("bbo", "HYPERLIQUID") in limits
    assert cfg.venue("HYPERLIQUID").bbo_conflate_ms == 100
    assert cfg.venue("COINBASE").books.symbols == ("BTC-USD",)
    assert cfg.venue("COINBASE").books.interval_ms == 50
    assert (
        cfg.venue("DERIBIT").books.interval_ms == 0 and len(cfg.venue("DERIBIT").books.symbols) == 5
    )


# ---- environment and cache ------------------------------------------------------------------


def test_directory_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv(fc.ENV_DIR, raising=False)
    assert fc.config_dir() == Path("/config")
    monkeypatch.setenv(fc.ENV_DIR, str(CONFIG))
    assert fc.load().exchange_names()[0] == "COINBASE"


def test_load_is_cached_until_a_file_changes(tmp_path):
    shutil.copytree(CONFIG / "exchanges", tmp_path / "exchanges")
    shutil.copy(CONFIG / "feeds.yaml", tmp_path / "feeds.yaml")
    first = fc.load(tmp_path)
    assert fc.load(tmp_path) is first
    p = tmp_path / "feeds.yaml"
    p.write_text(p.read_text().replace("BTC-USD, ETH-USD, AVAX-USD, SOL-USD]", "BTC-USD]", 1))
    second = fc.load(tmp_path)
    assert second is not first and second.venue("COINBASE").instruments[-1].symbol == "BTC-USD"


# ---- the two ingests agree while both exist ---------------------------------------------------


def test_spot_tickers_equal_the_python_ingest_feeds_yaml(cfg):
    """docker/cryptofeed/feeds.yaml stays until the Python ingest is removed: both must ask for
    the same spot symbols and channels."""
    import yaml

    old = yaml.safe_load((REPO / "docker" / "cryptofeed" / "feeds.yaml").read_text())
    for venue in old["venues"]:
        new = cfg.venue(venue["exchange"])
        assert [i.symbol for i in new.instruments] == venue["symbols"], venue["exchange"]
        assert new.trades == venue.get("trades", False)
        assert (new.bbo_conflate_ms is not None) == bool(venue.get("bbo"))
        books = venue.get("books")
        assert (new.books.symbols if new.books else None) == (
            tuple(books["symbols"]) if isinstance(books, dict) else None
        )
    assert {v["exchange"] for v in old["venues"]} == set(cfg.exchange_names("spot"))
