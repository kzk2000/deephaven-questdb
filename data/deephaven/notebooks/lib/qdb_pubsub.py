"""
Deephaven TableDataService backend fed by QuestDB *push* (the qdb.pubsub plugin), no polling.

    from qdb_pubsub import create_pubsub_table
    trades = create_pubsub_table("trades", history="15m")      # exact, ~ms after WAL apply

How it works. The plugin serves QuestDB's own wire protocol (QWP over WebSocket) on its own
port (default 9010). This module runs one long-lived query on it,

    SUBSCRIBE trades SNAPSHOT 15m

with the stock `questdb` Python client. The server answers with the table's rows in that
window (one consistent snapshot), then never ends the result: every applied WAL transaction
arrives as more RESULT_BATCH frames, already de-duplicated by QuestDB's DEDUP UPSERT KEYS
(exact re-sends never arrive; a changed value arrives once, as an update). `iter_arrow()`
hands those batches over as Arrow, which are appended to an in-memory log.

Why the TableDataService contract is easy here: TDS addresses rows by position and its size
may only grow. The log is append-only in arrival order, so positions never move, there is no
settle delay and no late-row cut-off (a late row is simply appended). Rows are not
re-ordered by timestamp; sort for display.

Two stream columns are added:
    qdb_op       0 insert, 1 update (same dedup key, new values), 2 upsert (key older than
                 the server's dedup window), 3 snapshot
    qdb_seq_txn  the QuestDB WAL transaction the row came from (snapshot rows: the snapshot's)

For tables with DEDUP keys, `.last_by(keys)` on the log gives the current value per key.

Out-of-band changes (UPDATE, TRUNCATE, ALTER, REPLACE_RANGE) end the stream with an error
saying so; like a dropped connection, the backend then resubscribes with a short snapshot
covering the gap and skips rows it already holds. Rows the table changed out-of-band are
not retracted (TDS cannot shrink).
"""

import bisect
import threading
import time

import pyarrow as pa
import pyarrow.compute as pc
import qdb_qwp
import qdb_auth
import questdb
from deephaven.experimental.table_data_service import TableDataService, TableDataServiceBackend
from deephaven.liveness_scope import LivenessScope
from qdb_backend import SINGLE_LOCATION_KEY, QuestDBTableKey

PUBSUB_CONF = "ws::addr=questdb:9010;"
DEFAULT_PAGE_SIZE = 64_000
COMPACT_ROWS = 65_536  # merge small pushed batches into chunks of about this many rows
RECONNECT_OVERLAP_SECONDS = 5  # extra snapshot window when resubscribing after a gap

OP_COLUMN = "qdb_op"
SEQ_COLUMN = "qdb_seq_txn"

if "_PUBSUB_BACKENDS" not in globals():
    _PUBSUB_BACKENDS = {}
    _PUBSUB_LOCK = threading.Lock()


class _ArrowLog:
    """Append-only Arrow row log with O(log n) positional slicing."""

    def __init__(self, schema: pa.Schema):
        self.schema = schema
        self._chunks = []  # pa.Table, each <= ~COMPACT_ROWS rows except the tail
        self._starts = []  # first position of each chunk
        self._tail = []  # small tables not yet compacted
        self._tail_rows = 0
        self.size = 0

    def append(self, table: pa.Table):
        if table.num_rows == 0:
            return
        self._tail.append(table)
        self._tail_rows += table.num_rows
        self.size += table.num_rows
        if self._tail_rows >= COMPACT_ROWS:
            self._seal()

    def _seal(self):
        if not self._tail:
            return
        merged = pa.concat_tables(self._tail).combine_chunks()
        self._starts.append(self.size - self._tail_rows)
        self._chunks.append(merged)
        self._tail = []
        self._tail_rows = 0

    def slice(self, offset: int, n: int) -> pa.Table:
        """Rows [offset, offset + n) clipped to size."""
        if self._tail:
            self._seal()  # rare relative to appends; keeps slicing simple
        end = min(offset + n, self.size)
        parts = []
        i = max(0, bisect.bisect_right(self._starts, offset) - 1)
        pos = offset
        while pos < end and i < len(self._chunks):
            start = self._starts[i]
            chunk = self._chunks[i]
            lo = pos - start
            take = min(chunk.num_rows - lo, end - pos)
            if take > 0:
                parts.append(chunk.slice(lo, take))
                pos += take
            i += 1
        if not parts:
            return self.schema.empty_table()
        return pa.concat_tables(parts)

    def tail_rows_since(self, ts_col: str, cutoff) -> set:
        """Full-row tuples of rows at or after `cutoff` (for gap de-duplication on reconnect)."""
        seen = set()
        data_cols = [c for c in self.schema.names if c not in (OP_COLUMN, SEQ_COLUMN)]
        for chunk in reversed(
            self._chunks + ([pa.concat_tables(self._tail)] if self._tail else [])
        ):
            ts = chunk.column(ts_col)
            if chunk.num_rows and ts[chunk.num_rows - 1].as_py() < cutoff:
                break
            recent = chunk.filter(pc.greater_equal(ts, pa.scalar(cutoff, ts.type)))
            for row in recent.select(data_cols).to_pylist():
                seen.add(tuple(_hashable(v) for v in row.values()))
        return seen


def _hashable(v):
    if isinstance(v, list):
        return tuple(_hashable(x) for x in v)
    return v


class PubSubBackend(TableDataServiceBackend):
    """One QuestDB table -> one Deephaven table, fed by pushed, de-duplicated rows."""

    def __init__(
        self,
        table_name: str,
        history: str = "15m",
        conf: str = PUBSUB_CONF,
        verbose: bool = False,
        symbols=None,
        symbol_column: str = "symbol",
    ):
        super().__init__()
        self.table_name = table_name
        self.where = qdb_auth.symbol_filter(symbols, symbol_column)
        self.history = history
        self.conf = conf
        self.verbose = verbose
        reader = qdb_qwp.QwpReader(flatten_arrays=False)
        try:
            base = reader.schema(table_name)
            ts = (
                reader.arrow(
                    f"SELECT designatedTimestamp AS ts FROM tables() WHERE table_name = '{table_name}'"
                )
                .column("ts")[0]
                .as_py()
            )
        finally:
            reader.close()
        if not ts:
            raise ValueError(f"{table_name} has no designated timestamp")
        self.ts_col = ts
        self.schema = base.append(pa.field(OP_COLUMN, pa.int8())).append(
            pa.field(SEQ_COLUMN, pa.int64())
        )
        self.log = _ArrowLog(self.schema)
        self.seq_txn = None  # last WAL transaction received
        self.resubscribes = 0
        self.skipped_on_reconnect = 0
        self._last_batch_time = time.time()
        self._lock = threading.RLock()
        self._size_cbs = {}
        self._stop = threading.Event()
        self._db = None
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"QuestDB-PubSub-{table_name}"
        )
        self._thread.start()
        print(f"[PubSub] '{table_name}' subscribing via {conf} (snapshot {history})")

    # ---- stream -------------------------------------------------------------------------

    def _run(self):
        first = True
        gap_from_wallclock = None
        while not self._stop.is_set():
            try:
                if self._db is None:
                    self._db = questdb.connect(qdb_auth.conf(self.conf))
                if first:
                    sql = (
                        f"SUBSCRIBE {self.table_name}"
                        + (f" SNAPSHOT {self.history}" if self.history else "")
                        + self.where
                    )
                    dedup = None
                else:
                    secs = int(time.time() - gap_from_wallclock) + RECONNECT_OVERLAP_SECONDS
                    sql = f"SUBSCRIBE {self.table_name} SNAPSHOT {secs}s{self.where}"
                    with self._lock:
                        dedup = self._recent_rows(secs)
                with self._db.query(sql) as result:
                    for rb in result.iter_arrow():
                        self._on_batch(rb, dedup)
                        self._last_batch_time = time.time()
                        gap_from_wallclock = None
                        if (
                            dedup is not None
                            and rb.num_rows
                            and rb.column(OP_COLUMN)[rb.num_rows - 1].as_py() != 3
                        ):
                            dedup = None  # snapshot part is over
                        first = False
                        if self._stop.is_set():
                            result.cancel()
                            return
            except Exception as e:  # stream ended: reset, disconnect, server restart
                if self._stop.is_set():
                    return
                print(
                    f"[PubSub] '{self.table_name}' stream ended: {type(e).__name__}: {e}; resubscribing"
                )
                try:
                    if self._db is not None:
                        self._db.close()
                except Exception:
                    pass
                self._db = None
                if not first:
                    self.resubscribes += 1
                    # cover everything since the last batch we actually received
                    gap_from_wallclock = min(
                        gap_from_wallclock or self._last_batch_time, self._last_batch_time
                    )
                self._stop.wait(1.0)
                continue

    def _recent_rows(self, secs):
        if self.log.size == 0:
            return None
        ts_type = self.schema.field(self.ts_col).type
        unit = getattr(ts_type, "unit", "us")
        scale = {"s": 1, "ms": 1_000, "us": 1_000_000, "ns": 1_000_000_000}[unit]
        cutoff = int((time.time() - secs) * scale)
        return self.log.tail_rows_since(
            self.ts_col, pa.scalar(cutoff, pa.int64()).cast(ts_type).as_py()
        )

    def _on_batch(self, rb, dedup):
        if rb.num_rows == 0:
            return
        table = qdb_qwp.normalize(pa.Table.from_batches([rb]), False)
        table = table.select(self.schema.names).cast(self.schema)
        if dedup:
            data_cols = [c for c in self.schema.names if c not in (OP_COLUMN, SEQ_COLUMN)]
            keep = [
                tuple(_hashable(v) for v in row.values()) not in dedup
                for row in table.select(data_cols).to_pylist()
            ]
            kept = table.filter(pa.array(keep))
            self.skipped_on_reconnect += table.num_rows - kept.num_rows
            table = kept
        with self._lock:
            self.log.append(table)
            if table.num_rows:
                self.seq_txn = table.column(SEQ_COLUMN)[table.num_rows - 1].as_py()
            size = self.log.size
            cbs = list(self._size_cbs.values())
        if self.verbose:
            print(
                f"[PubSub] '{self.table_name}' +{table.num_rows} rows, size {size:,}, seqTxn {self.seq_txn}"
            )
        for cb in cbs:
            cb(size)

    def stop(self):
        self._stop.set()
        try:
            if self._db is not None:
                self._db.close()
        except Exception:
            pass

    # ---- TableDataService -----------------------------------------------------------

    def table_schema(self, table_key, schema_cb, failure_cb):
        try:
            schema_cb(self.schema, None)
        except Exception as e:
            failure_cb(e)

    def table_locations(self, table_key, location_cb, success_cb, failure_cb):
        try:
            location_cb(SINGLE_LOCATION_KEY, None)
            success_cb()
        except Exception as e:
            failure_cb(e)

    def subscribe_to_table_locations(self, table_key, location_cb, success_cb, failure_cb):
        self.table_locations(table_key, location_cb, success_cb, failure_cb)
        return lambda: None

    def table_location_size(self, table_key, table_location_key, size_cb, failure_cb):
        try:
            with self._lock:
                size = self.log.size
            size_cb(size)
        except Exception as e:
            failure_cb(e)

    def subscribe_to_table_location_size(
        self, table_key, table_location_key, size_cb, success_cb, failure_cb
    ):
        token = object()
        try:
            with self._lock:
                self._size_cbs[token] = size_cb
                size = self.log.size
            size_cb(size)
            success_cb()
        except Exception as e:
            failure_cb(e)

        def unsubscribe():
            with self._lock:
                self._size_cbs.pop(token, None)

        return unsubscribe

    def column_values(
        self, table_key, table_location_key, col, offset, min_rows, max_rows, values_cb, failure_cb
    ):
        try:
            with self._lock:
                page = self.log.slice(offset, max_rows)
            values_cb(pa.table({col: page.column(col)}))
        except Exception as e:
            failure_cb(e)


def create_pubsub_table(
    table_name: str,
    history: str = "15m",
    conf: str = PUBSUB_CONF,
    page_size: int = DEFAULT_PAGE_SIZE,
    verbose: bool = False,
    use_liveness_scope: bool = True,
    symbols=None,
    symbol_column: str = "symbol",
):
    """Ticking Deephaven table of everything QuestDB applies to `table_name`, pushed.

    history: initial snapshot window ("30s", "15m", "2h", "1d", "ALL", or None for none).
    conf: QWP connection string of the pub/sub port.
    symbols: only rows whose `symbol_column` (SYMBOL) is one of these, filtered by QuestDB.
    The backend is shared per (table, symbols); re-running a notebook reuses it.
    """
    bkey = (
        table_name,
        tuple(symbols) if symbols and not isinstance(symbols, str) else symbols,
        symbol_column,
    )
    with _PUBSUB_LOCK:
        backend = _PUBSUB_BACKENDS.get(bkey)
        if backend is None:
            backend = PubSubBackend(
                table_name,
                history=history,
                conf=conf,
                verbose=verbose,
                symbols=symbols,
                symbol_column=symbol_column,
            )
            _PUBSUB_BACKENDS[bkey] = backend
    tds = TableDataService(backend=backend, page_size=page_size)
    key = QuestDBTableKey(table_name)
    if use_liveness_scope:
        scope = LivenessScope()
        with scope.open():
            return tds.make_table(key, refreshing=True)
    return tds.make_table(key, refreshing=True)


def get_pubsub_backend(table_name: str):
    with _PUBSUB_LOCK:
        return next(
            (
                b
                for k, b in _PUBSUB_BACKENDS.items()
                if (k[0] if isinstance(k, tuple) else k) == table_name
            ),
            None,
        )


def stop_pubsub():
    """Stop every pub/sub stream (tables stop ticking; their rows stay readable)."""
    with _PUBSUB_LOCK:
        backends = list(_PUBSUB_BACKENDS.values())
        _PUBSUB_BACKENDS.clear()
    for b in backends:
        b.stop()
    print(f"[PubSub] stopped {len(backends)} stream(s)")
