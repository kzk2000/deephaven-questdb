"""qdb_subscribe: the SUBSCRIBE statement and the reconnect loop, with a fake connection."""

import sys
import threading
from pathlib import Path

notebooks = Path(__file__).parent.parent.parent.parent.parent / "data" / "deephaven" / "notebooks"
sys.path.insert(0, str(notebooks / "lib"))

from qdb_subscribe import subscribe_batches, subscribe_sql  # noqa: E402


def test_subscribe_sql():
    assert subscribe_sql("trades") == "SUBSCRIBE trades"
    assert subscribe_sql("trades", "15m") == "SUBSCRIBE trades SNAPSHOT 15m"
    where = " WHERE \"symbol\" IN ('A')"
    assert subscribe_sql("bbo", "2m", where) == f"SUBSCRIBE bbo SNAPSHOT 2m{where}"


class FakeResult:
    def __init__(self, batches, error):
        self.batches, self.error, self.cancelled = batches, error, False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_arrow(self):
        yield from self.batches
        if self.error:
            raise self.error

    def cancel(self):
        self.cancelled = True


class FakeDb:
    def __init__(self, script, sqls):
        self.script, self.sqls, self.closed = script, sqls, False

    def query(self, sql):
        self.sqls.append(sql)
        return FakeResult(*self.script.pop(0))

    def close(self):
        self.closed = True


def test_reconnects_with_failure_count_and_closes_broken_connection():
    sqls, dbs, errors, waits = [], [], [], []
    script = [(["a", "b"], RuntimeError("reset")), (["c"], None)]
    stop = threading.Event()

    def connect(conf):
        dbs.append(FakeDb(script, sqls))
        return dbs[-1]

    got = []
    for rb in subscribe_batches(
        "ws::addr=x;",
        lambda failures: f"sql{failures}",
        stop=stop,
        connect=connect,
        on_error=errors.append,
        wait=waits.append,
    ):
        got.append(rb)
        if rb == "c":
            stop.set()
    assert got == ["a", "b", "c"]
    assert sqls == ["sql0", "sql1"]  # first start, then the bridge after one failure
    assert len(dbs) == 2 and dbs[0].closed and not dbs[1].closed
    assert [str(e) for e in errors] == ["reset"] and waits == [1.0]


def test_stop_ends_quietly_after_error():
    stop = threading.Event()
    script = [([], RuntimeError("boom"))]
    errors = []

    def connect(conf):
        stop.set()  # stopped while connecting/streaming
        return FakeDb(script, [])

    assert list(subscribe_batches("c", lambda f: "q", stop=stop, connect=connect)) == []
    assert errors == []


def test_failing_process_resubscribes_without_losing_the_batch():
    sqls, applied, errors = [], [], []
    # the first stream delivers a, b; applying b fails once; the resubscribed stream replays b, c
    script = [(["a", "b"], None), (["b", "c"], None)]
    stop = threading.Event()
    failed = []

    def process(rb):
        if rb == "b" and not failed:
            failed.append(rb)
            raise ValueError("apply failed")
        applied.append(rb)
        if rb == "c":
            stop.set()

    list(
        subscribe_batches(
            "c",
            lambda failures: f"sql{failures}",
            stop=stop,
            process=process,
            connect=lambda conf: FakeDb(script, sqls),
            on_error=errors.append,
            wait=lambda s: None,
        )
    )
    assert applied == ["a", "b", "c"]
    assert sqls == ["sql0", "sql1"] and [str(e) for e in errors] == ["apply failed"]
