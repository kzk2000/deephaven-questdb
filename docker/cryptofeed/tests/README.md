# Cryptofeed / QuestDB tests

Run from the repo root: `make pytest` (pinned tool versions through uvx; the supported way).
`pyproject.toml` sets `testpaths = ["docker/cryptofeed/tests"]`. The cryptofeed image does not
contain the tests, so `docker exec cryptofeed pytest` does not work.

```
tests/
├── conftest.py           # fixtures: `writer` (throwaway test_* tables), `wait_for_rows`, mocks
├── unit/                 # no QuestDB needed: the SDK sender is mocked (unit/conftest.py)
│   ├── test_writer.py, test_imports.py, test_init_tables.py   # writer, schema DDL
│   ├── test_ingest.py, test_synthetic_feed.py                 # sharded ingest, synthetic feed
│   ├── test_perps.py, test_perps_script.py, test_liquidity.py # perps and liquidity metrics
│   ├── test_binance_ws.py, test_bybit_ws.py, test_pins.py     # venue subclasses, version pins
│   ├── test_prefix.py, test_pagecache.py, test_qdb_feed.py,   # Deephaven live-table logic
│   │   test_hybrid_core.py, test_qwp_normalize.py             #   (notebooks/lib)
│   └── test_crossarb_lib.py, test_perps_dash_lib.py           # dashboard libraries
├── integration/          # need QuestDB on localhost:9000: writer -> table -> SQL
├── simulation/           # need QuestDB: simulated multi-exchange book feed
├── utils/                # manual scripts, not collected by pytest
│   ├── check_trades.py, verify_data.py, system_status.py      # read the live tables
│   └── synthetic_feed.py                                      # SYNTH-labelled rows (see its docstring)
└── run_tests.sh          # same suites through pytest, after checking QuestDB answers
```

Tests never write to the live `trades` / `orderbooks`: the `writer` fixture targets
`test_trades_<id>` / `test_orderbooks_<id>` and drops them on teardown; the other tests that
create tables use `test_*` names too.

## Running

```bash
make pytest                                        # everything
cd docker/cryptofeed/tests && ./run_tests.sh unit  # or integration | simulation | all
uvx pytest docker/cryptofeed/tests/unit/test_writer.py -v   # one file (needs numpy, questdb, pyarrow:
                                                            # copy the --with flags from the Makefile)
```

Integration and simulation tests need QuestDB: `docker compose up -d questdb` (`make test` also
checks it). A `Connection refused` means QuestDB is not up yet (wait for its healthcheck).
`QUESTDB_TEST_HOST` / `QUESTDB_TEST_PORT` point them at a disposable QuestDB instead (REST and QWP share the port); CI runs them that way against the plugin image.

## Writing tests

The `src/` modules are imported by bare name (`from questdb_writer import QuestDBWriter`); the
test modules put `docker/cryptofeed/src` on `sys.path` first (ruff E402 is ignored for tests in
`pyproject.toml`). Unit tests get the mocked SDK sender automatically (autouse fixtures in
`unit/conftest.py`), integration tests the real one through the `writer` fixture:

```python
def test_trade_roundtrip(writer, mock_trade, wait_for_rows):
    writer.write_trade(mock_trade)
    wait_for_rows(writer, writer.trades_table)   # flushes, then polls count()
```

## Manual scripts

`utils/check_trades.py`, `verify_data.py` and `system_status.py` read the live tables;
`synthetic_feed.py` writes labelled test rows (see its docstring for the clean-up).
