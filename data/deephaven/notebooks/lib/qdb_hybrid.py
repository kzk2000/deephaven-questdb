"""
Live QuestDB table in Deephaven of any size: exact, pushed, low latency, RAM-bounded.

    from qdb_hybrid import create_hybrid_table
    trades = create_hybrid_table("trades")                        # whole table, ticking
    books = create_hybrid_table("orderbooks", history_seconds=900)

Rows live in QuestDB; Deephaven positions are segments over it (see qdb_hybrid_core):
history and anything older than ~settle is re-read from QuestDB on demand (one range query
per page, canonical order), the live tail is served from a bounded RAM cache of rows the
qdb.pubsub plugin just pushed, and late rows are appended (never dropped, never displacing).

Latency path for a new row: QuestDB applies it -> the plugin pushes it (ms) -> it folds into
the table once `settle_seconds` behind the wall clock (checked every 10 ms) -> Deephaven's next
update cycle picks it up from RAM. No polling, no SQL on the hot path.

Extra columns: qdb_op (0 insert, 1 update, 2 upsert, 3 snapshot, 4 history re-read) and
qdb_seq_txn (WAL transaction of pushed rows). Use last_by(dedup keys) for current values.
"""

import threading
import time

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import qdb_prefix
import qdb_qwp
import qdb_auth
import questdb
from deephaven.experimental.table_data_service import TableDataService, TableDataServiceBackend
from deephaven.liveness_scope import LivenessScope
from qdb_backend import SINGLE_LOCATION_KEY, QuestDBTableKey
from qdb_hybrid_core import (
    OP_HISTORY,
    OP_INSERT,
    OP_SNAPSHOT,
    OP_UPDATE,
    LiveFeed,
    LiveIndex,
    freeze_history,
    history_from_buckets,
    start_live,
)
from qdb_pagecache import PageCache

PUBSUB_CONF = "ws::addr=questdb:9010;"
DEFAULT_SETTLE_SECONDS = 0.15  # starting point; adapts to the observed arrival lag
MIN_SETTLE_SECONDS = 0.02
MAX_SETTLE_SECONDS = 2.0
SETTLE_QUANTILE = 0.99  # rows later than this quantile of arrival lag become LATE rows
SETTLE_WINDOW_SECONDS = 60.0
DEFAULT_PAGE_SIZE = 64_000
HOT_BUDGET_ROWS = 262_144  # live tail kept in RAM; older rows are re-read from QuestDB
SEGMENT_SECONDS = 1.0
TICK_SECONDS = 0.01
OP_COLUMN, SEQ_COLUMN = "qdb_op", "qdb_seq_txn"
TICKS = {"ns": 1_000_000_000, "us": 1_000_000}

if "_HYBRID_BACKENDS" not in globals():
    _HYBRID_BACKENDS = {}
    _HYBRID_LOCK = threading.Lock()


def _hashable(v):
    return tuple(_hashable(x) for x in v) if isinstance(v, list) else v


class ArrowOps:
    """Row storage for LiveIndex on pyarrow Tables of the published schema."""

    def __init__(self, schema, ts_col, key_cols, sort_cols, array_cols):
        self.schema = schema
        self.ts = ts_col
        self.key_cols = key_cols  # dedup keys (incl. ts), or every data column without dedup
        self.sort_cols = sort_cols
        self.array_cols = array_cols
        self.data_cols = [c for c in schema.names if c not in (OP_COLUMN, SEQ_COLUMN)]
        self._ticks_cache = (None, None)  # (table, numpy ticks) of the last fetched page

    @staticmethod
    def num_rows(t):
        return t.num_rows

    def concat(self, parts):
        parts = [p for p in parts if p.num_rows] or parts[:1]
        return parts[0] if len(parts) == 1 else pa.concat_tables(parts)

    @staticmethod
    def slice(t, lo, n):
        return t.slice(lo, n)

    def _ticks(self, t):
        return pc.cast(t.column(self.ts), pa.int64())

    def split_ts(self, t, w):
        below = pc.less(self._ticks(t), w)
        return t.filter(below), t.filter(pc.invert(below))

    def drop_counted(self, t, w0, f0):
        counted = pc.and_(pc.less(self._ticks(t), w0), pc.less_equal(t.column(SEQ_COLUMN), f0))
        return t.filter(pc.invert(pc.fill_null(counted, False)))

    def keys(self, t):
        cols = [t.column(c).to_pylist() for c in self.key_cols]
        return [tuple(_hashable(v) for v in row) for row in zip(*cols)]

    def new_keys(self, t):
        ins = t.filter(pc.is_in(t.column(OP_COLUMN), pa.array([0, OP_SNAPSHOT], pa.int8())))
        return list(zip(self.keys(ins), self._ticks(ins).to_pylist()))

    def collapse(self, t):
        """Last values per key, first op (an insert later updated is still an insert)."""
        if not pc.any(pc.equal(t.column(OP_COLUMN), OP_UPDATE)).as_py():
            return t
        ops = t.column(OP_COLUMN).to_pylist()
        first, last = {}, {}
        for i, k in enumerate(self.keys(t)):
            first.setdefault(k, ops[i])
            last[k] = i
        idx = sorted(last.values())
        keys = self.keys(t)
        out = t.take(pa.array(idx, pa.int64()))
        new_ops = pa.array([first[keys[i]] for i in idx], pa.int8())
        return out.set_column(out.schema.get_field_index(OP_COLUMN), OP_COLUMN, new_ops)

    def sort(self, t):
        if t.num_rows < 2:
            return t
        t = t.sort_by([(c, "ascending") for c in self.sort_cols]).combine_chunks()
        if self.array_cols:
            scalar = [t.column(c).to_pylist() for c in self.sort_cols]
            arrays = [t.column(c).to_pylist() for c in self.array_cols]
            perm = qdb_prefix.tie_order(
                list(zip(*scalar)), lambda i: tuple(repr(a[i]) for a in arrays)
            )
            if perm is not None:
                t = t.take(pa.array(perm, pa.int64()))
        return t

    def exclude(self, t, excl):
        left = dict(excl)
        keep = []
        for k in self.keys(t):
            if left.get(k, 0) > 0:
                left[k] -= 1
                keep.append(False)
            else:
                keep.append(True)
        return t.filter(pa.array(keep))

    def ts_range(self, t, lo, hi):
        """Rows of a timestamp-sorted page in [lo, hi): two binary searches, no scan."""
        cached, ticks = self._ticks_cache
        if cached is not t:
            ticks = self._ticks(t).to_numpy(zero_copy_only=False)
            self._ticks_cache = (t, ticks)
        a = int(np.searchsorted(ticks, lo, "left"))
        b = int(np.searchsorted(ticks, hi, "left"))
        return t.slice(a, b - a)

    def fit(self, t, n):
        have = t.num_rows
        if have >= n:
            return t.slice(0, n), have - n, 0
        pad = pa.table(
            {f.name: pa.nulls(n - have, f.type) for f in self.schema}, schema=self.schema
        )
        return pa.concat_tables([t, pad]), 0, n - have

    @staticmethod
    def as_history(t):
        return t

    def live_ts(self, t, k):
        live = t.filter(pc.equal(t.column(OP_COLUMN), OP_INSERT))
        n = live.num_rows
        if n == 0:
            return []
        step = max(1, n // k)
        return self._ticks(live.slice(0, n)).to_pylist()[::step][:k]

    @staticmethod
    def max_seq(t):
        return pc.max(t.column(SEQ_COLUMN)).as_py() if t.num_rows else None


class HybridBackend(TableDataServiceBackend):
    def __init__(
        self,
        table_name,
        history_seconds=None,
        settle_seconds=DEFAULT_SETTLE_SECONDS,
        conf=PUBSUB_CONF,
        hot_budget_rows=HOT_BUDGET_ROWS,
        verbose=False,
        adaptive=True,
    ):
        super().__init__()
        t = self.table_name = table_name
        self.conf = conf
        self.verbose = verbose
        self._reader = qdb_qwp.QwpReader(flatten_arrays=False)
        cols = self._rows(
            f"SELECT \"column\", type, designated, upsertKey FROM table_columns('{t}')"
        )
        ts = [c for c, _, d, _ in cols if d]
        if not ts:
            raise ValueError(f"{t} has no designated timestamp")
        self.ts_col = ts[0]
        types = {c: ty for c, ty, _, _ in cols}
        unit = "ns" if types[self.ts_col] == "TIMESTAMP_NS" else "us"
        self._cast = "timestamp_ns" if unit == "ns" else "timestamp"
        tps = TICKS[unit]
        arrays = [c for c, ty, _, _ in cols if "[]" in ty]
        upsert = [c for c, _, _, k in cols if k]
        order = qdb_prefix.order_by([c for c, _, _, _ in cols], upsert, self.ts_col, arrays)
        base = self._reader.schema(t)
        self.schema = base.append(pa.field(OP_COLUMN, pa.int8())).append(
            pa.field(SEQ_COLUMN, pa.int64())
        )
        data_cols = list(base.names)
        self.ops = ArrowOps(
            self.schema,
            self.ts_col,
            upsert or data_cols,
            [c for c in order if c not in arrays],
            arrays,
        )
        self._select = ", ".join(f'"{c}"' for c in data_cols)
        self._size_cbs = {}
        self._pages = PageCache(ttl_seconds=5.0, max_entries=16)
        self._db = None

        def now_ticks():
            return time.time_ns() * tps // 1_000_000_000

        self.feed = LiveFeed(
            self._subscribe,
            now_ticks,
            self._notify,
            tick_seconds=TICK_SECONDS,
            applied_txn=self._applied_txn,
        )
        align = tps // 1_000_000
        w0 = now_ticks() - int(settle_seconds * tps)
        w0 -= w0 % align
        if history_seconds is None:
            oldest = self._rows(f"SELECT cast(min({self.ts_col}) as long) FROM '{t}'")[0][0]
            start = oldest if oldest is not None else w0
        else:
            start = w0 - int(history_seconds * tps)

        def histogram():
            """Exact history counts as of one WAL transaction, from the plugin (an MVCC-pinned
            TableReader); SQL fallback (bracketed, retried) e.g. for parquet partitions."""
            try:
                db = questdb.connect(qdb_auth.conf(self.conf))
                try:
                    h = db.query(f"HISTOGRAM {t} FROM {start} TO {w0} BUCKET {tps}").to_arrow()
                finally:
                    db.close()
                b, n, f = (h.column(c).to_pylist() for c in ("bucket", "n", "seq_txn"))
                bounds, cum = history_from_buckets(
                    start, w0, [(x, y) for x, y in zip(b[:-1], n[:-1])]
                )
                return bounds, cum, f[-1]
            except Exception as e:  # noqa: BLE001
                print(f"[Hybrid:{t}] HISTOGRAM unavailable ({e}); counting over SQL")

                def build_index():
                    prefix = qdb_prefix.StablePrefix(
                        count=self._count,
                        max_ts=lambda: w0,
                        buckets=self._buckets,
                        start=start,
                        settle_seconds=0,
                        unit=unit,
                        log=lambda m: print(f"[Hybrid:{t}] {m}"),
                    )
                    prefix.target = lambda: max(prefix._floor(w0), prefix.start)
                    prefix.initialize()
                    return list(prefix.bounds), list(prefix.cum)

                return freeze_history(self._applied_txn, build_index)

        def make_index(bounds, cum, f0):
            return LiveIndex(
                self.ops,
                w0,
                f0,
                bounds,
                cum,
                settle_ticks=int(settle_seconds * tps),
                align_ticks=align,
                segment_ticks=int(SEGMENT_SECONDS * tps),
                hot_budget_rows=hot_budget_rows,
                adaptive=adaptive,
                min_settle=int(MIN_SETTLE_SECONDS * tps),
                max_settle=int(MAX_SETTLE_SECONDS * tps),
                settle_quantile=SETTLE_QUANTILE,
                settle_window=int(SETTLE_WINDOW_SECONDS * tps),
            )

        def start_thread(fn):
            threading.Thread(target=fn, daemon=True, name=f"QuestDB-Live-{t}").start()

        started = time.perf_counter()
        index = start_live(self.feed, w0, histogram, make_index, start_thread)
        print(
            f"[Hybrid:{t}] {index.size:,} rows ({sum(1 for s in index.segments)} segments) in "
            f"{time.perf_counter() - started:.2f} s; pushed from seqTxn {index.f0}, settle {settle_seconds}s, "
            f"order {', '.join(order)}"
        )

    # ---- QuestDB I/O -----------------------------------------------------------------

    def _rows(self, sql):
        return [tuple(r.values()) for r in self._reader.arrow(sql).to_pylist()]

    def _lit(self, ticks):
        return f"cast({int(ticks)} as {self._cast})"

    def _count(self, lo, hi):
        return int(
            self._rows(
                f"SELECT count() FROM '{self.table_name}' WHERE {self.ts_col} >= {self._lit(lo)} "
                f"AND {self.ts_col} < {self._lit(hi)}"
            )[0][0]
        )

    def _buckets(self, lo, hi):
        ts = self.ts_col
        return self._rows(
            f"SELECT cast({ts} as long), n FROM (SELECT {ts}, count() n FROM '{self.table_name}' "
            f"WHERE {ts} >= {self._lit(lo)} AND {ts} < {self._lit(hi)} SAMPLE BY 1s) ORDER BY 1"
        )

    def _applied_txn(self):
        return int(
            self._rows(f"SELECT writerTxn FROM wal_tables() WHERE name = '{self.table_name}'")[0][0]
        )

    def _fetch_range(self, lo, hi):
        ts = self.ts_col
        page = self._reader.page_sql(
            f"SELECT {self._select} FROM '{self.table_name}' WHERE {ts} >= {self._lit(lo)} "
            f"AND {ts} < {self._lit(hi)} ORDER BY {ts}"
        )
        page = page.select(self.ops.data_cols).cast(
            pa.schema([self.schema.field(c) for c in self.ops.data_cols])
        )
        page = page.append_column(
            pa.field(OP_COLUMN, pa.int8()), pa.array([OP_HISTORY] * page.num_rows, pa.int8())
        ).append_column(pa.field(SEQ_COLUMN, pa.int64()), pa.nulls(page.num_rows, pa.int64()))
        return self.ops.sort(page)

    def _subscribe(self, since):
        try:
            if self._db is None:
                self._db = questdb.connect(qdb_auth.conf(self.conf))
            with self._db.query(f"SUBSCRIBE {self.table_name} SINCE {int(since)}") as result:
                for rb in result.iter_arrow():
                    table = qdb_qwp.normalize(pa.Table.from_batches([rb]), False)
                    yield table.select(self.schema.names).cast(self.schema)
        except BaseException:
            try:
                if self._db is not None:
                    self._db.close()
            finally:
                self._db = None
            raise

    def _notify(self, size):
        for cb in list(self._size_cbs.values()):
            cb(size)
        if self.verbose:
            print(f"[Hybrid:{self.table_name}] size {size:,} {self.stats()}")

    def stats(self):
        with self.feed.lock:
            s = self.feed.index.stats() if self.feed.index else {}
        s.update(
            resubscribes=self.feed.resubscribes,
            read_retries=self.feed.read_retries,
            batches=self.feed.batches,
        )
        return s

    def size(self):
        with self.feed.lock:
            return self.feed.index.size if self.feed.index else 0

    def stop(self):
        self.feed.stop()
        for closer in (lambda: self._db and self._db.close(), self._reader.close):
            try:
                closer()
            except Exception:
                pass

    # ---- TableDataService --------------------------------------------------------------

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
            size_cb(self.size())
        except Exception as e:
            failure_cb(e)

    def subscribe_to_table_location_size(
        self, table_key, table_location_key, size_cb, success_cb, failure_cb
    ):
        token = object()
        try:
            self._size_cbs[token] = size_cb
            size_cb(self.size())
            success_cb()
        except Exception as e:
            failure_cb(e)
        return lambda: self._size_cbs.pop(token, None)

    def column_values(
        self, table_key, table_location_key, col, offset, min_rows, max_rows, values_cb, failure_cb
    ):
        """Deephaven asks per column; one read serves every column of the page."""
        try:
            page = self._pages.get_range(
                offset,
                min_rows,
                max_rows,
                lambda: self.feed.read(offset, max_rows, self._fetch_range),
            )
            values_cb(pa.table({col: page.column(col)}))
        except Exception as e:
            failure_cb(e)


def create_hybrid_table(
    table_name,
    history_seconds=None,
    settle_seconds=DEFAULT_SETTLE_SECONDS,
    conf=PUBSUB_CONF,
    page_size=DEFAULT_PAGE_SIZE,
    hot_budget_rows=HOT_BUDGET_ROWS,
    verbose=False,
    use_liveness_scope=True,
    adaptive=True,
):
    """Ticking Deephaven table over a QuestDB table of any size (see module docstring).

    history_seconds: how far back the table starts (None: the whole table)
    settle_seconds: how long a row waits before folding into place (the starting value when
        adaptive: it then follows the p99 arrival lag within [0.02, 2] s); rows later than that
        are appended as late rows instead, so it trades latency for order, never correctness
    hot_budget_rows: live-tail rows served from RAM; older positions are re-read from QuestDB
    """
    with _HYBRID_LOCK:
        backend = _HYBRID_BACKENDS.get(table_name)
        if backend is None:
            backend = HybridBackend(
                table_name,
                history_seconds,
                settle_seconds,
                conf,
                hot_budget_rows,
                verbose,
                adaptive,
            )
            _HYBRID_BACKENDS[table_name] = backend
    tds = TableDataService(backend=backend, page_size=page_size)
    key = QuestDBTableKey(table_name)
    if use_liveness_scope:
        with LivenessScope().open():
            return tds.make_table(key, refreshing=True)
    return tds.make_table(key, refreshing=True)


def get_hybrid_backend(table_name):
    with _HYBRID_LOCK:
        return _HYBRID_BACKENDS.get(table_name)


def stop_hybrid():
    with _HYBRID_LOCK:
        backends = list(_HYBRID_BACKENDS.values())
        _HYBRID_BACKENDS.clear()
    for b in backends:
        b.stop()
    print(f"[Hybrid] stopped {len(backends)} table(s)")
