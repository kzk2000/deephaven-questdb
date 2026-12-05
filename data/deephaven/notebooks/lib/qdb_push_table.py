"""
Pushed QuestDB rows -> ticking Deephaven table, via a table publisher. Bounded live window.

    from qdb_push_table import push_table
    trades = push_table("trades", snapshot="15m", capacity=200_000)

The qdb.pubsub plugin speaks QWP, so the stock questdb client reads the subscription as an
endless query; each pushed Arrow batch goes straight into Deephaven. Rows are de-duplicated by
QuestDB (qdb_op: 0 insert, 1 update, 3 snapshot) and keep their arrival order.
"""

import threading

import pyarrow as pa
import qdb_auth
import qdb_qwp
from deephaven import arrow as dharrow
from deephaven.execution_context import get_exec_ctx
from deephaven.stream.table_publisher import table_publisher
from deephaven.table_factory import ring_table
from qdb_feed import _definition_for
from qdb_subscribe import subscribe_batches, subscribe_sql

PUBSUB_CONF = "ws::addr=questdb:9010;"


def push_table(
    table_name,
    snapshot="15m",
    capacity=200_000,
    conf=PUBSUB_CONF,
    symbols=None,
    symbol_column="symbol",
):
    schema = qdb_qwp.QwpReader().schema(table_name)  # table columns (Deephaven-hinted)
    schema = schema.append(pa.field("qdb_op", pa.int8())).append(
        pa.field("qdb_seq_txn", pa.int64())
    )
    blink, publisher = table_publisher(f"push_{table_name}", _definition_for(schema))
    ctx = get_exec_ctx()

    where = qdb_auth.symbol_filter(symbols, symbol_column)

    def sql_for(failures):  # after a failure bridge the gap (may repeat a few rows)
        return subscribe_sql(table_name, snapshot if failures == 0 else "10s", where)

    def run():
        for rb in subscribe_batches(
            conf,
            sql_for,
            on_error=lambda e: print(f"[push:{table_name}] {type(e).__name__}: {e}; resubscribing"),
        ):
            try:
                t = qdb_qwp.normalize(pa.Table.from_batches([rb]), False)
                with ctx:
                    publisher.add(dharrow.to_table(t.select(schema.names).cast(schema)))
            except Exception as e:  # a batch that cannot be published is dropped, not fatal
                print(f"[push:{table_name}] {type(e).__name__}: {e}; batch dropped")

    threading.Thread(target=run, daemon=True, name=f"push-{table_name}").start()
    return ring_table(blink, capacity)  # bounded: the last `capacity` rows
