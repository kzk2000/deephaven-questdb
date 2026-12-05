"""
One endless QuestDB push subscription as a generator of Arrow record batches, with reconnects.

Shared by qdb_push_table (a table publisher) and qdb_pubsub (a TableDataService backend); the
qdb.pubsub plugin speaks QWP, so the stock questdb client reads the stream as an endless query.

    for rb in subscribe_batches(conf, lambda attempt: subscribe_sql("trades", "15m")):
        ...

`sql_for(failures)` gives the statement of every (re)connection (0 failures so far = the first
start), so a caller can bridge the gap with a shorter SNAPSHOT after a failure. The connection is made with
`qdb_auth.conf`, so each reconnect picks up a refreshed token.
"""

import threading

import qdb_auth

RECONNECT_WAIT_SECONDS = 1.0


def subscribe_sql(table, snapshot=None, where=""):
    """`SUBSCRIBE <table> [SNAPSHOT <snapshot>] [WHERE ...]` (`where` from qdb_auth.symbol_filter)."""
    return f"SUBSCRIBE {table}" + (f" SNAPSHOT {snapshot}" if snapshot else "") + where


def _connect(conf):
    import questdb  # imported late: the pure part above needs no QuestDB client

    return questdb.connect(qdb_auth.conf(conf))


def subscribe_batches(
    conf,
    sql_for,
    stop=None,
    process=None,
    on_connect=None,
    on_error=None,
    connect=_connect,
    wait=None,
):
    """Yield the record batches of the subscription, resubscribing forever.

    stop: threading.Event; when set the generator ends (a running stream is cancelled)
    process(rb): applies each batch; if it raises, the stream ends like a network error and
        resubscribes (the caller's `sql_for` bridges the gap), so no rows are lost
    on_connect(db): called with every new connection (the owner can close it to unblock a read)
    on_error(exc): called after a stream ended with an exception, before the back-off wait
    connect, wait: injectable for tests (`wait(seconds)` defaults to `stop.wait` / a fresh Event)
    """
    stop = stop or threading.Event()
    wait = wait or stop.wait
    failures = 0
    db = None
    while not stop.is_set():
        try:
            if db is None:
                db = connect(conf)
                if on_connect:
                    on_connect(db)
            with db.query(sql_for(failures)) as result:
                for rb in result.iter_arrow():  # one batch per push, never ends
                    if process:
                        process(rb)
                    yield rb
                    if stop.is_set():
                        result.cancel()
                        return
        except Exception as e:  # stream ended: reset, UPDATE/ALTER, server restart, network
            if stop.is_set():
                return
            failures += 1
            if on_error:
                on_error(e)
            try:
                if db is not None:
                    db.close()
            except Exception:
                pass
            db = None
            wait(RECONNECT_WAIT_SECONDS)
