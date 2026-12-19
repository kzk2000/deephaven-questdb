# Cryptofeed / QuestDB tests

Run from the repo root: `make pytest` (pinned tool versions through uvx; the supported way).
`pyproject.toml` sets `testpaths = ["docker/cryptofeed/tests"]`. The cryptofeed image does not
contain the tests, so `docker exec cryptofeed pytest` does not work.

```
tests/
├── conftest.py           # fixtures: `writer` (throwaway test_* tables), `wait_for_rows`, mocks
├── unit/                 # no QuestDB needed: the SDK sender is mocked (unit/conftest.py)
│   ├── writer, schema: test_writer.py, test_writer_review.py, test_trades_writer.py,
│   │   test_init_tables.py, test_imports.py
│   ├── ingest: test_ingest.py, test_writer_channel.py, test_hardkill.py, test_feeds_yaml.py,
│   │   test_synthetic_feed.py
│   ├── perps and venues: test_perps.py, test_perps_feeds.py, test_liquidity.py, test_binance_ws.py,
│   │   test_bybit_ws.py, test_okx_ws.py, test_coinbase.py, test_venue_drift.py, test_pins.py
│   ├── ops: test_health_check.py (scripts/health_check.py)
│   └── notebook libs (data/deephaven/notebooks/lib): test_qdb_feed.py, test_qwp_normalize.py,
│       test_crossarb_lib.py, test_perps_dash_lib.py (the files CI runs on Python 3.12 are listed in
│       the `notebook-lib-py312` job)
├── integration/          # need a disposable QuestDB (QUESTDB_TEST_PORT): writer -> table -> SQL
├── simulation/           # need QuestDB: simulated multi-exchange book feed
└── utils/                # manual script, not collected by pytest: synthetic_feed.py (SYNTH-labelled
                          # rows, see its docstring)

Tests never write to the live `trades` / `orderbooks`: the `writer` fixture targets
`test_trades_<id>` / `test_orderbooks_<id>` and drops them on teardown; the other tests that
create tables use `test_*` names too.

## Running

```bash
make pytest                                        # unit tests (no QuestDB)
QUESTDB_TEST_PORT=39000 make pytest-integration    # integration + simulation, disposable QuestDB
uvx pytest docker/cryptofeed/tests/unit/test_writer.py -v   # one file (needs numpy, questdb, pyarrow:
                                                            # copy the --with flags from the Makefile)
```

Integration and simulation tests create and drop `test_*` tables, so they need a DISPOSABLE QuestDB: point
`QUESTDB_TEST_HOST` / `QUESTDB_TEST_PORT` at it (REST and QWP share the port; `docker/e2e/run.sh` gives one on
39000). On the stack's default ports (9000, 9009, 9010, 8812) the run stops before the first test unless
`QDB_TEST_ALLOW_DEFAULT_PORTS=1` (CI sets it for its throwaway QuestDB).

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

Live-table checks are `make health` and `make test`; `utils/synthetic_feed.py` writes labelled test rows (see its docstring for the clean-up).
`tests/ops/` (repository root, not here) holds the `scripts/stack_down.py` tests; CI runs it in the `cryptofeed-py313` job.

## Pytest flags and troubleshooting

```bash
uvx ... pytest -x               # stop at the first failure
uvx ... pytest --lf             # rerun the failures
uvx ... pytest -vv -s unit/test_writer.py::test_name
uvx ... pytest simulation/ --durations=10
```

(`...` = the `--with` flags of the Makefile's `pytest` target.)

| Suite | Needs QuestDB | Purpose |
|---|---|---|
| `unit/` | no | component logic (SDK sender mocked) |
| `integration/` | yes | writer to table to SQL |
| `simulation/` | yes (10-30 s) | multi-exchange order book feed |

- `ConnectionRefusedError` / "QuestDB is not running": start it (`docker compose up -d questdb`) and wait for its healthcheck.
- `ModuleNotFoundError: questdb_writer`: the test module is missing the `sys.path.insert` of `docker/cryptofeed/src` (copy it from an existing test).
- A test leaves `test_*` tables behind when it is killed: `DROP TABLE test_...` by hand.
