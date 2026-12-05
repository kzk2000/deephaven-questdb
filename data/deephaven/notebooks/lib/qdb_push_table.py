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
import questdb
from deephaven import arrow as dharrow
from deephaven.execution_context import get_exec_ctx
from deephaven.stream.table_publisher import table_publisher
from deephaven.table_factory import ring_table
from qdb_feed import _definition_for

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

    def run():
        where = qdb_auth.symbol_filter(symbols, symbol_column)
        sql = f"SUBSCRIBE {table_name}" + (f" SNAPSHOT {snapshot}" if snapshot else "") + where
        while True:
            try:
                db = questdb.connect(qdb_auth.conf(conf))
                with db.query(sql) as result:
                    for rb in result.iter_arrow():  # one batch per push, never ends
                        t = qdb_qwp.normalize(pa.Table.from_batches([rb]), False)
                        with ctx:
                            publisher.add(dharrow.to_table(t.select(schema.names).cast(schema)))
            except Exception as e:  # stream ended (server restart, UPDATE/ALTER, network)
                print(f"[push:{table_name}] {type(e).__name__}: {e}; resubscribing")
                sql = f"SUBSCRIBE {table_name} SNAPSHOT 10s{where}"  # bridge the gap (may repeat a few rows)
                threading.Event().wait(1.0)

    threading.Thread(target=run, daemon=True, name=f"push-{table_name}").start()
    return ring_table(blink, capacity)  # bounded: the last `capacity` rows
