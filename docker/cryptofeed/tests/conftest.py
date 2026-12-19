"""
Shared pytest fixtures for QuestDB writer tests
"""

import os
import sys
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import pytest

# Never write __pycache__ next to imported sources: the notebook libs live in the folder the
# Deephaven IDE shows, so cached bytecode there would appear in its file explorer.
sys.dont_write_bytecode = True

# The notebook libs read config/ through lib/feeds_config.py (default folder /config, as in the
# containers): point it at the repository's copy.
os.environ.setdefault("FEEDS_CONFIG_DIR", str(Path(__file__).resolve().parents[3] / "config"))

# Add src directory to path
src_path = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(src_path))

import time
from collections import OrderedDict

from questdb_writer import QuestDBWriter

# QUESTDB_TEST_HOST / QUESTDB_TEST_PORT point the integration suites at a disposable QuestDB
# (REST + QWP share one port); the defaults are the local stack.
TEST_HOST = os.environ.get("QUESTDB_TEST_HOST", "localhost")
TEST_PORT = int(os.environ.get("QUESTDB_TEST_PORT", "9000"))


# the stack's published QuestDB ports: tests that write there write to the live database
LIVE_PORTS = (8812, 9000, 9009, 9010)


def refuses_live_target(host, port, allow=None):
    """Message when `host:port` looks like the live QuestDB (default ports on this machine) and
    QDB_TEST_ALLOW_DEFAULT_PORTS is not 1 (CI's throwaway QuestDB), else None."""
    allow = os.environ.get("QDB_TEST_ALLOW_DEFAULT_PORTS") if allow is None else allow
    if allow == "1" or port not in LIVE_PORTS:
        return None
    if host not in ("localhost", "127.0.0.1", "::1", "questdb"):
        return None
    return (
        f"refusing to run the integration / simulation tests against {host}:{port}: these are "
        "the live stack's ports and the tests create and drop tables there. Point "
        "QUESTDB_TEST_HOST / QUESTDB_TEST_PORT at a disposable QuestDB (make pytest-integration), "
        "or set QDB_TEST_ALLOW_DEFAULT_PORTS=1 if the server on that port is disposable."
    )


def pytest_collection_modifyitems(config, items):
    """Stop before any write when integration / simulation tests are selected for the live port."""
    if any({"integration", "simulation"} & set(Path(str(i.fspath)).parts) for i in items):
        message = refuses_live_target(TEST_HOST, TEST_PORT)
        if message:
            pytest.exit(message, returncode=2)


@pytest.fixture
def questdb_host():
    """QuestDB host for testing"""
    return TEST_HOST


def _drop_table(host, table):
    """Best-effort DROP TABLE through the REST API."""
    params = urllib.parse.urlencode({"query": f"DROP TABLE IF EXISTS {table}"})
    try:
        urllib.request.urlopen(f"http://{host}:{TEST_PORT}/exec?{params}", timeout=10).read()
    except Exception:
        pass


def _wait_for_rows(writer, table, min_rows=1, timeout=15.0):
    """Flush the writer and poll until `table` has at least `min_rows` rows."""
    writer.flush()
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = writer.execute_sql(f"SELECT count() FROM {table}")
        if result and result.get("dataset") and result["dataset"][0][0] >= min_rows:
            return result["dataset"][0][0]
        time.sleep(0.25)
    raise AssertionError(f"{table} did not reach {min_rows} rows within {timeout}s")


@pytest.fixture
def wait_for_rows():
    """Helper: flush a writer and poll until a table has rows."""
    return _wait_for_rows


@pytest.fixture
def writer(questdb_host):
    """QuestDB writer that targets throwaway tables, never the live trades/orderbooks.

    Tables are auto-created by the first write and dropped on teardown.
    """
    suffix = uuid.uuid4().hex[:8]
    w = QuestDBWriter(
        host=questdb_host,
        ilp_port=TEST_PORT,
        http_port=TEST_PORT,
        verbose=False,
        trades_table=f"test_trades_{suffix}",
        orderbooks_table=f"test_orderbooks_{suffix}",
    )
    yield w
    w.close()
    _drop_table(questdb_host, w.trades_table)
    _drop_table(questdb_host, w.orderbooks_table)


@pytest.fixture
def mock_orderbook():
    """Create a mock orderbook for testing"""

    class MockBook:
        def __init__(self):
            self.exchange = "TEST"
            self.symbol = "BTC-USD"
            self.timestamp = time.time()

            # Create mock orderbook data
            self.book = type(
                "obj",
                (object,),
                {
                    "bids": OrderedDict(
                        {
                            50000.0: 1.5,
                            49999.0: 2.0,
                            49998.0: 1.0,
                            49997.0: 0.5,
                            49996.0: 3.0,
                        }
                    ),
                    "asks": OrderedDict(
                        {
                            50001.0: 1.2,
                            50002.0: 0.8,
                            50003.0: 2.5,
                            50004.0: 1.8,
                            50005.0: 0.3,
                        }
                    ),
                },
            )()

    return MockBook()


@pytest.fixture
def mock_trade():
    """Create a mock trade for testing"""
    return {
        "exchange": "TEST",
        "symbol": "BTC-USD",
        "side": "buy",
        "price": 50000.0,
        "amount": 0.5,
        "id": "test123",
        "timestamp": time.time(),
        "receipt_timestamp": time.time(),
        "type": "limit",
    }
