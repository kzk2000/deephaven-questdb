"""scripts/health_check.py: thresholds -> problems (pure logic, no QuestDB)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import health_check as hc  # noqa: E402

REPO_CONFIG = Path(__file__).resolve().parents[2] / "config"
CONFIG = hc.load_config(REPO_CONFIG)
NOW = 1_000_000.0
GB = 1_000_000_000


def cfg(**kw):
    return {**hc.DEFAULTS, **kw}


def snap(**kw):
    s = {
        "now": NOW,
        "latest": {"trades": {"COINBASE": NOW - 1}, "bbo": {"KRAKEN": NOW - 1}},
        "counters": [
            {
                "worker": "coinbase",
                "channel": "trades",
                "rejections": 0,
                "discarded": 0,
                "lag_p99_ms": 3.0,
                "last": NOW - 5,
            }
        ],
        "wal": [{"name": "trades", "suspended": False, "lag": 2, "error": ""}],
        "views": [{"name": "orderbooks_1s", "status": "valid", "reason": None}],
        "tables": [
            {"table_name": "orderbooks", "table_write_amp_p99": 1.0, "table_suspended": False}
        ],
        "disk": {"free_bytes": 200 * GB, "total_bytes": 500 * GB, "data_bytes": 2 * GB},
        "pubsub": None,
    }
    s.update(kw)
    return s


AGES = {("trades", "COINBASE"): 120, ("bbo", "KRAKEN"): 30}


def test_healthy():
    assert hc.evaluate(snap(), cfg(), AGES) == []


def test_stale_and_missing_feed():
    s = snap(latest={"trades": {"COINBASE": NOW - 500}, "bbo": {}})
    p = hc.evaluate(s, cfg(), AGES)
    assert any("trades/COINBASE" in x and "500s" in x for x in p)
    assert any("bbo/KRAKEN has no rows" in x for x in p)


def test_counters_and_lag():
    c = {
        "worker": "kraken",
        "channel": "books",
        "rejections": 2,
        "discarded": 0,
        "resent": 5,
        "lag_p99_ms": 80.0,
        "last": NOW,
    }
    p = hc.evaluate(snap(counters=[c]), cfg(), AGES)
    assert any("kraken/books rejections +2" in x for x in p)
    assert any("resent +5" in x for x in p)
    assert any("loop lag" in x for x in p)
    assert not any("discarded" in x for x in p)


def test_missing_resent_and_null_counters_tolerated():
    c = {
        "worker": "ingest",
        "channel": "writer",
        "rejections": None,
        "discarded": None,
        "lag_p99_ms": None,
        "last": NOW,
    }
    assert hc.evaluate(snap(counters=[c]), cfg(), AGES) == []


def test_ingest_stats_stale():
    c = {"worker": "ingest", "rejections": 0, "discarded": 0, "lag_p99_ms": 1.0, "last": NOW - 600}
    assert any("ingest_stats" in x for x in hc.evaluate(snap(counters=[c]), cfg(), AGES))
    assert any("no rows" in x for x in hc.evaluate(snap(counters=[]), cfg(), AGES))


def test_wal_views_write_amp():
    s = snap(
        wal=[
            {"name": "a", "suspended": True, "lag": 0, "error": "disk full"},
            {"name": "b", "suspended": False, "lag": 5000, "error": ""},
        ],
        views=[
            {"name": "v", "status": "invalid", "reason": "base table truncated"},
            {"name": "r", "status": "refreshing", "reason": None},
        ],
        tables=[
            {
                "table_name": "orderbooks",
                "table_write_amp_p99": 300.0,
                "table_write_amp_count": 5000,
                "table_suspended": False,
            }
        ],
    )
    p = hc.evaluate(s, cfg(), AGES)
    assert any("a suspended disk full" in x for x in p)
    assert any("b apply lag 5000" in x for x in p)
    assert any("view: v" in x for x in p) and not any("view: r" in x for x in p)
    assert any("write amp: orderbooks" in x for x in p)


def test_a_view_that_stopped_refreshing_is_reported_although_valid():
    def view(age, name="orderbooks_1s"):
        last = None if age is None else NOW - age
        return snap(views=[{"name": name, "status": "valid", "reason": None, "last": last}])

    ages = {**AGES, ("orderbooks", "COINBASE"): 600}
    s = view(10)
    s["latest"]["orderbooks"] = {"COINBASE": NOW - 1}
    assert hc.evaluate(s, cfg(), ages) == []
    s["views"][0]["last"] = NOW - 300
    assert any("orderbooks_1s newest bucket 300s old" in x for x in hc.evaluate(s, cfg(), ages))
    # orderbooks switched off: nothing to refresh from
    assert hc.evaluate(view(300), cfg(), AGES) == []
    assert hc.evaluate(view(120, "perps_liquidity_1m"), cfg(), AGES) == []
    assert any("has no rows" in x for x in hc.evaluate(view(None, "perps_trades_10s"), cfg(), AGES))
    tight = hc.build_config({"view_age.perps_liquidity_1m": "60"})
    assert len(hc.evaluate(view(120, "perps_liquidity_1m"), tight, AGES)) == 1


def test_write_amp_p99_needs_samples():
    def tab(n, p90=1.0):
        return [
            {
                "table_name": "perps_trades_10s",
                "table_write_amp_p90": p90,
                "table_write_amp_p99": 186.0,
                "table_write_amp_count": n,
                "table_suspended": False,
            }
        ]

    assert hc.evaluate(snap(tables=tab(52)), cfg(), AGES) == []
    assert any("p99 186" in x for x in hc.evaluate(snap(tables=tab(900)), cfg(), AGES))
    # p90 is judged at any sample count
    assert any("p90 50" in x for x in hc.evaluate(snap(tables=tab(52, 50.0)), cfg(), AGES))
    # per-table override through --set
    c = hc.build_config({"write_amp_p99.perps_trades_10s": "500"})
    assert hc.evaluate(snap(tables=tab(900)), c, AGES) == []
    c = hc.build_config({"write_amp_min_samples": "10"})
    assert any("p99" in x for x in hc.evaluate(snap(tables=tab(52)), c, AGES))


def test_write_amp_only_watched_tables():
    def amp(name):
        return snap(
            tables=[{"table_name": name, "table_write_amp_p99": 3e5, "table_suspended": False}]
        )

    assert hc.evaluate(amp("ingest_stats"), cfg(), AGES) == []
    for name in ("trades", "perps_liquidity"):  # stamped by the writer: append-only
        assert any("write amp" in x for x in hc.evaluate(amp(name), cfg(), AGES)), name


def test_disk_and_pubsub():
    s = snap(
        disk={"free_bytes": 5 * GB, "total_bytes": 500 * GB, "data_bytes": 42 * GB},
        pubsub={"ok": False, "detail": "no batch", "seconds": 8},
    )
    p = hc.evaluate(s, cfg(), AGES)
    assert any("GB free" in x for x in p)
    assert any("42.0 GB" in x for x in p)
    assert any("pubsub" in x for x in p)
    skipped = snap(pubsub={"ok": None, "detail": "skipped", "seconds": None})
    assert hc.evaluate(skipped, cfg(), AGES) == []


def test_thresholds_configurable():
    s = snap(
        counters=[{"worker": "w", "rejections": 0, "discarded": 0, "lag_p99_ms": 3.0, "last": NOW}]
    )
    assert any("loop lag" in x for x in hc.evaluate(s, hc.build_config({"lag_p99_ms": "1"}), AGES))
    ages = hc.expected_ages(CONFIG, {"age.bbo.HYPERLIQUID": "5"})
    assert ages[("bbo", "HYPERLIQUID")] == 5.0


def test_expected_freshness_comes_from_the_config():
    ages = hc.expected_ages(CONFIG)
    assert ("bbo", "KRAKEN") in ages and ("bbo", "BITSTAMP") not in ages
    assert ("orderbooks", "OKX") in ages and ages[("orderbooks", "HYPERLIQUID")] == 90
    # the limits health_check has always used
    assert ages[("trades", "COINBASE")] == 120 and ages[("orderbooks", "KRAKEN")] == 30
    assert ages[("trades", "DERIBIT")] == 60 and ages[("perps_liquidity", "HYPERLIQUID")] == 90
    assert ages[("bbo", "HYPERLIQUID")] == 30 and ("bbo", "DERIBIT") not in ages


def test_removing_a_venue_from_the_config_stops_monitoring_it():
    ages = hc.expected_ages(
        hc.load_config(
            REPO_CONFIG / "testdata" / "valid" / "fewer_exchanges", REPO_CONFIG / "exchanges"
        )
    )
    assert {v for _, v in ages}.isdisjoint({"KRAKEN", "OKX"})
    assert ("trades", "COINBASE") in ages


def test_parse_ts_nanoseconds():
    assert abs(hc.parse_ts("1970-01-01T00:00:01.500000123Z") - 1.5) < 1e-6
    assert hc.parse_ts(None) is None


def test_orderbooks_switch_drops_orderbooks_freshness():
    on = hc.expected_ages(CONFIG)
    off = hc.expected_ages(CONFIG, orderbooks=False)
    assert ("orderbooks", "KRAKEN") in on and ("orderbooks", "DERIBIT") in on
    assert not [k for k in off if k[0] == "orderbooks"]
    assert ("trades", "KRAKEN") in off and ("perps_liquidity", "DERIBIT") in off
    forced = hc.expected_ages(CONFIG, {"age.orderbooks.KRAKEN": "5"}, orderbooks=False)
    assert forced[("orderbooks", "KRAKEN")] == 5.0


def test_resolve_orderbooks():
    for v in ("0", "false", "No", " OFF "):
        assert not hc.orderbooks_enabled(v)
    for v in ("1", "true", "", None):
        assert hc.orderbooks_enabled(v)
    assert not hc.resolve_orderbooks("off", env={})
    assert hc.resolve_orderbooks("on", env={"INGEST_ORDERBOOKS": "0"})
    assert not hc.resolve_orderbooks("auto", env={"INGEST_ORDERBOOKS": "0"})
    assert not hc.resolve_orderbooks("auto", env={}, container_value="off")
    assert hc.resolve_orderbooks("auto", env={}, container_value=None)
    # the running container wins over a stale shell export
    assert not hc.resolve_orderbooks("auto", env={"INGEST_ORDERBOOKS": "1"}, container_value="0")
    assert hc.resolve_orderbooks("auto", env={"INGEST_ORDERBOOKS": "1"}, container_value="1")
    assert not hc.resolve_orderbooks("auto", env={"INGEST_ORDERBOOKS": "0"}, container_value=None)


def test_container_env_silent_without_docker(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(hc.subprocess, "run", boom)
    assert hc.container_orderbooks_env() is None


def test_ingest_container_flag(monkeypatch):
    seen = []

    def fake_env(container="ingest"):
        seen.append(container)
        return "0"

    monkeypatch.setattr(hc, "container_orderbooks_env", fake_env)
    monkeypatch.setattr(hc, "run_check", lambda *a, **k: ([], {}))
    monkeypatch.delenv("INGEST_CONTAINER", raising=False)
    assert hc.main(["--url", "http://127.0.0.1:1"]) == 0
    assert hc.main(["--url", "http://127.0.0.1:1", "--ingest-container", "e2e-ingest"]) == 0
    monkeypatch.setenv("INGEST_CONTAINER", "side-ingest")
    assert hc.main(["--url", "http://127.0.0.1:1"]) == 0
    assert hc.main(["--url", "http://127.0.0.1:1", "--orderbooks", "on"]) == 0  # not inspected
    assert seen == ["ingest", "e2e-ingest", "side-ingest"]


def _stat(t, rej, disc, resent=0, lag=1.0, worker="w", channel="c"):
    return {
        "worker": worker,
        "channel": channel,
        "rejections": rej,
        "discarded": disc,
        "resent": resent,
        "loop_lag_p99_ms": lag,
        "timestamp": f"2026-12-19T10:00:{t:02d}.000000Z",
    }


def test_counter_growth_sums_increases():
    rows = [_stat(0, 5, 100), _stat(1, 5, 110), _stat(2, 7, 110, resent=3)]
    (g,) = hc.counter_growth(rows)
    assert (g["rejections"], g["discarded"], g["resent"]) == (2, 10, 3)
    assert g["lag_p99_ms"] == 1.0 and g["last"] is not None


def test_counter_growth_ignores_what_predates_a_restart():
    # discarded was 500 hours ago; the process restarted (counters from 0) and nothing grew since
    rows = [_stat(0, 0, 500), _stat(1, 0, 500), _stat(2, 0, 0), _stat(3, 0, 0)]
    (g,) = hc.counter_growth(rows)
    assert g["discarded"] == 0
    # growth after the restart counts, growth before it too
    rows = [_stat(0, 0, 500), _stat(1, 0, 510), _stat(2, 0, 0), _stat(3, 0, 4)]
    (g,) = hc.counter_growth(rows)
    assert g["discarded"] == 10 + 0 + 4


def test_counter_growth_per_worker_and_nulls():
    rows = [
        _stat(0, 0, 0, worker="a"),
        _stat(1, None, None, worker="b"),
        _stat(2, 3, 0, worker="a"),
    ]
    got = {g["worker"]: g for g in hc.counter_growth(rows)}
    assert got["a"]["rejections"] == 3
    assert got["b"]["rejections"] is None
    problems = hc.evaluate(snap(counters=list(got.values())), cfg(), AGES)
    assert any("a/c rejections +3" in x for x in problems)


def test_dir_size_leaves_out_pre_restore(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "f").write_bytes(b"x" * 200_000)
    (tmp_path / "db" / ".pre-restore-20260101-000000").mkdir()
    (tmp_path / "db" / ".pre-restore-20260101-000000" / "old").write_bytes(b"x" * 5_000_000)
    size = hc.dir_size(tmp_path / "db")
    assert size is not None and size < 1_000_000
