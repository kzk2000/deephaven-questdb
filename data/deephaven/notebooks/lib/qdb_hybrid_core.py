"""
Pure logic of the live QuestDB -> Deephaven table (no Deephaven, pyarrow or QuestDB imports;
row storage and queries are injected, so this is unit tested without a server).

Deephaven's TableDataService addresses rows by position and its size may only grow. QuestDB
keeps every row, so nothing here stores rows long-term: positions are a sequence of segments

    RANGE  rows with lo <= ts < hi that existed when the segment was published, `count` of
           them, in canonical order (timestamp, dedup keys, every other column). Re-readable
           from QuestDB at any time with one range query.
    LATE   rows that arrived after their RANGE was published (ts below the watermark), in
           arrival order, kept in RAM (rare; Deephaven cannot insert them mid-table).

Driven by the qdb.pubsub push stream `SUBSCRIBE t SINCE W0` (snapshot of ts >= W0, then every
applied transaction, already de-duplicated by QuestDB):

  * history below W0 is counted once from QuestDB (1 s buckets) at applied transaction F0,
    after the subscription exists (pushed rows with ts < W0 and seq <= F0 are already counted)
  * pushed rows with ts >= W (the watermark) wait in `pending` (RAM, ~settle seconds of rows)
  * every few ms the watermark moves to now - settle; pending rows below it are *folded*: the
    count comes from the push itself (no SQL), the rows stay in a bounded hot cache so the
    live tail is served from RAM, and later re-reads come from QuestDB in the same order
  * a pushed row below the watermark is late: appended as LATE (visible at once), and if it is
    a new key it is excluded from its RANGE when that range is re-read, so it can never
    displace a counted row. Updates of existing keys are appended too (a change log: use
    last_by(keys) for current values).

Exactness does not depend on timing: a row is either in the pending set when its range folds
(counted) or it arrives after (late). Settle only trades latency against how many rows end
up LATE.
"""

import bisect
import threading
import time

OP_INSERT, OP_UPDATE, OP_UPSERT, OP_SNAPSHOT, OP_HISTORY = 0, 1, 2, 3, 4
RANGE, LATE = "range", "late"


def hashable(v):
    """A row value as a hashable (Arrow lists, also nested, become tuples), for dedup sets."""
    return tuple(hashable(x) for x in v) if isinstance(v, list) else v


class Segment:
    __slots__ = ("kind", "pos", "count", "lo", "hi", "excl", "rows", "hot")

    def __init__(self, kind, pos, count, lo=None, hi=None, rows=None, hot=None):
        self.kind = kind
        self.pos = pos
        self.count = count
        self.lo = lo
        self.hi = hi
        self.excl = None  # {key: n} late inserts inside [lo, hi), removed on re-read
        self.rows = rows  # LATE: the rows
        self.hot = hot  # RANGE: canonical rows while cached


class LiveIndex:
    """Segments + pending + watermark. Not thread safe: LiveFeed holds one lock around it.

    ops (injected row storage; Arrow in qdb_hybrid, lists in the tests):
      num_rows(rows) -> int                  concat(list) -> rows       slice(rows, lo, n)
      split_ts(rows, w) -> (below, at_or_above)          by designated timestamp
      drop_counted(rows, w0, f0) -> rows     drop ts < w0 and seq <= f0 (already in history)
      new_keys(rows) -> [(key, ts)]          keys of INSERT/SNAPSHOT rows (late-row exclusion)
      collapse(rows) -> rows                 last version per key, identity without updates
      sort(rows) -> rows                     canonical order
      exclude(rows, excl) -> rows            remove excl[key] occurrences per key
      ts_range(rows, lo, hi) -> rows         lo <= ts < hi of already sorted rows
      fit(rows, n) -> (rows, extra, missing)  first n rows, null-padded to n
      as_history(rows) -> rows               mark rows re-read from QuestDB
      max_seq(rows) -> int or None           highest WAL transaction in a pushed batch
      live_ts(rows, k) -> [ticks]            up to k timestamps of newly inserted rows (op 0)

    Adaptive settle: the watermark trails now by the observed arrival lag (now - ts of pushed
    live rows) at quantile `settle_quantile` over the last `settle_window` ticks, plus 20 %, clamped to
    [min_settle, max_settle]. Latency then follows what the pipeline really delivers, and only
    rows later than that quantile become LATE.
    """

    def __init__(
        self,
        ops,
        w0,
        f0,
        history_bounds,
        history_cum,
        settle_ticks,
        align_ticks,
        segment_ticks,
        hot_budget_rows,
        adaptive=False,
        min_settle=None,
        max_settle=None,
        settle_quantile=0.99,
        settle_window=None,
        samples_per_batch=32,
        max_samples=4096,
    ):
        self.ops = ops
        self.adaptive = adaptive
        self.min_settle = settle_ticks if min_settle is None else min_settle
        self.max_settle = 20 * settle_ticks if max_settle is None else max_settle
        self.settle_quantile = settle_quantile
        self.settle_window = settle_window
        self._samples_per_batch = samples_per_batch
        self._max_samples = max_samples
        self._lags = []  # (arrival tick, lag ticks)
        self._samples_seen = 0
        self._settle_at = -(10**9)
        self.w0, self.f0 = w0, f0
        self.w = w0
        self.settle = settle_ticks
        self.align = align_ticks
        self.segment_ticks = segment_ticks
        self.hot_budget = hot_budget_rows
        self.segments = []
        self._pos = []
        self._ranges = []
        self._range_lo = []
        self.size = 0
        self.pending = []
        self.pending_rows = 0
        self.hot_rows = 0
        self.late_rows = 0
        self.extra_rows = 0
        self.missing_rows = 0
        self.max_seq = f0  # highest transaction seen on the stream (or counted in history)
        self.last_read_extra = 0
        for k in range(len(history_cum) - 1):
            n = history_cum[k + 1] - history_cum[k]
            if n:
                self._append(Segment(RANGE, 0, n, history_bounds[k], history_bounds[k + 1]))

    # ---- building ------------------------------------------------------------------

    def _append(self, seg):
        seg.pos = self.size
        self.segments.append(seg)
        self._pos.append(seg.pos)
        if seg.kind == RANGE:
            self._ranges.append(seg)
            self._range_lo.append(seg.lo)
        self.size += seg.count

    def _range_of(self, ts):
        i = bisect.bisect_right(self._range_lo, ts) - 1
        if i >= 0 and self._ranges[i].lo <= ts < self._ranges[i].hi:
            return self._ranges[i]
        return None

    def push(self, batch, now_ticks, received_ticks=None):
        """One pushed batch (received at received_ticks, default now). Returns True when the
        size grew."""
        ops = self.ops
        grew = False
        if ops.num_rows(batch):
            m = ops.max_seq(batch)
            if m is not None and m > self.max_seq:
                self.max_seq = m
            if self.adaptive:
                self._observe_lag(batch, now_ticks if received_ticks is None else received_ticks)
            below, above = ops.split_ts(batch, self.w)
            if ops.num_rows(below):
                below = ops.drop_counted(below, self.w0, self.f0)
            n = ops.num_rows(below)
            if n:
                grew = True
                for key, ts in ops.new_keys(below):
                    seg = self._range_of(ts)
                    if seg is not None:
                        if seg.excl is None:
                            seg.excl = {}
                        seg.excl[key] = seg.excl.get(key, 0) + 1
                self.late_rows += n
                last = self.segments[-1] if self.segments else None
                if last is not None and last.kind == LATE:
                    last.rows = ops.concat([last.rows, below])
                    last.count += n
                    self.size += n
                else:
                    self._append(Segment(LATE, 0, n, rows=below))
            if ops.num_rows(above):
                self.pending.append(above)
                self.pending_rows += ops.num_rows(above)
        return self.fold(now_ticks) or grew

    def _observe_lag(self, batch, now):
        for ts in self.ops.live_ts(batch, self._samples_per_batch):
            self._lags.append((now, max(0, now - ts)))
            self._samples_seen += 1
        if len(self._lags) > self._max_samples:
            del self._lags[: len(self._lags) - self._max_samples]
        if self.settle_window is not None:
            cutoff = now - self.settle_window
            i = 0
            while i < len(self._lags) and self._lags[i][0] < cutoff:
                i += 1
            if i:
                del self._lags[:i]
        # recompute at most every ~100 samples (cheap: sort of <= max_samples numbers)
        if self._lags and self._samples_seen - self._settle_at >= 100:
            lags = sorted(lag for _, lag in self._lags)
            q = lags[min(len(lags) - 1, int(len(lags) * self.settle_quantile))]
            self.settle = max(self.min_settle, min(self.max_settle, q + q // 5))
            self._settle_at = self._samples_seen

    def fold(self, now_ticks):
        """Advance the watermark to now - settle. Returns True when the size grew."""
        w_new = now_ticks - self.settle
        w_new -= w_new % self.align
        if w_new <= self.w:
            return False
        ops = self.ops
        folded = None
        if self.pending:
            rows = self.pending[0] if len(self.pending) == 1 else ops.concat(self.pending)
            folded, rest = ops.split_ts(rows, w_new)
            self.pending = [rest] if ops.num_rows(rest) else []
            self.pending_rows = ops.num_rows(rest)
        lo, self.w = self.w, w_new
        last = self.segments[-1] if self.segments else None
        mergeable = (
            last is not None
            and last.kind == RANGE
            and last.hi == lo
            and w_new - last.lo < self.segment_ticks
        )
        if folded is None or ops.num_rows(folded) == 0:
            if mergeable:
                last.hi = w_new  # extend over the empty interval: no positions change
            return False
        folded = ops.sort(ops.collapse(folded))
        n = ops.num_rows(folded)
        if n == 0:
            return False
        if mergeable and last.hot is not None:
            last.hi = w_new
            last.hot = ops.concat([last.hot, folded])  # later timestamps: canonical order kept
            last.count += n
            self.size += n
        else:
            self._append(Segment(RANGE, 0, n, lo, w_new, hot=folded))
        self.hot_rows += n
        self._evict()
        return True

    def _evict(self):
        if self.hot_rows <= self.hot_budget:
            return
        for seg in self._ranges:  # oldest first; never the segment still growing
            if seg.hot is not None and seg is not self.segments[-1]:
                self.hot_rows -= seg.count
                seg.hot = None
                if self.hot_rows <= self.hot_budget:
                    return

    def reset_pending(self):
        """A new subscription re-sends everything at or above the watermark."""
        self.pending, self.pending_rows = [], 0

    # ---- reading ---------------------------------------------------------------------

    def plan(self, offset, n):
        """Snapshot what [offset, offset + n) needs, under the caller's lock (cheap: references
        to immutable row objects, copies of exclusion sets). execute() then does the I/O
        without the lock, so a slow page load never stalls the push stream.

        All cold RANGEs of the page share ONE query over [first lo, last hi): RANGEs are in
        timestamp order, and LATE / hot rows interleaved between them come from RAM."""
        end = min(offset + n, self.size)
        if offset >= end:
            return []
        i = bisect.bisect_right(self._pos, offset) - 1
        items = []
        pos = offset
        while pos < end:
            seg = self.segments[i]
            lo = pos - seg.pos
            k = min(seg.count - lo, end - pos)
            if seg.kind == LATE or seg.hot is not None:
                items.append(("rows", seg.rows if seg.kind == LATE else seg.hot, lo, k))
            else:
                items.append(
                    (
                        "cut",
                        seg.lo,
                        seg.hi,
                        seg.count,
                        dict(seg.excl) if seg.excl else None,
                        lo,
                        lo + k,
                    )
                )
            pos += k
            i += 1
        return items

    def execute(self, items, fetch_range):
        """Rows of a plan (no lock needed). Returns (rows or None, extra, missing)."""
        ops = self.ops
        cuts = [it for it in items if it[0] == "cut"]
        fetched = fetch_range(cuts[0][1], cuts[-1][2]) if cuts else None
        parts, extra_all, missing_all = [], 0, 0
        for item in items:
            if item[0] == "rows":
                _, rows, lo, k = item
                parts.append(ops.slice(rows, lo, k))
                continue
            _, s_lo, s_hi, count, excl, a, b = item
            rows = ops.ts_range(fetched, s_lo, s_hi)
            if excl:
                rows = ops.exclude(rows, excl)
            rows, extra, missing = ops.fit(rows, count)
            extra_all += extra
            missing_all += missing
            parts.append(ops.as_history(ops.slice(rows, a, b - a)))
        if not parts:
            return None, 0, 0
        return (parts[0] if len(parts) == 1 else ops.concat(parts)), extra_all, missing_all

    def read(self, offset, n, fetch_range):
        """plan + execute in one call (single-threaded use and tests)."""
        rows, extra, missing = self.execute(self.plan(offset, n), fetch_range)
        self.last_read_extra = extra
        self.extra_rows += extra
        self.missing_rows += missing
        return rows

    def stats(self):
        return {
            "size": self.size,
            "segments": len(self.segments),
            "watermark": self.w,
            "settle": self.settle,
            "pending_rows": self.pending_rows,
            "hot_rows": self.hot_rows,
            "late_rows": self.late_rows,
            "extra_rows": self.extra_rows,
            "missing_rows": self.missing_rows,
        }


def history_from_buckets(start, w0, buckets):
    """(bounds, cum) segments over [start, w0) from [(bucket_start, n), ...] sorted, as
    returned by the plugin's HISTOGRAM (epoch-aligned buckets; the first may start before
    `start`, the last ends at w0)."""
    bounds, cum = [start], [0]
    for k, (b, n) in enumerate(buckets):
        if n <= 0:
            continue
        lo = max(b, start)
        if lo > bounds[-1]:
            bounds.append(lo)  # an empty gap before this bucket: zero rows
            cum.append(cum[-1])
        cum.append(cum[-1] + n)
        nxt = buckets[k + 1][0] if k + 1 < len(buckets) else w0
        bounds.append(min(max(nxt, lo), w0))
    if bounds[-1] < w0:
        bounds.append(w0)
        cum.append(cum[-1])
    return bounds, cum


def freeze_history(applied_txn, build_index, attempts=8, pause=lambda: time.sleep(0.02)):
    """Count history at a known applied transaction. build_index() -> (bounds, cum).
    Returns (bounds, cum, F). Retries until the table holds still; otherwise F = the first
    read, which can only duplicate a late row, never lose one."""
    first = None
    for _ in range(attempts):
        before = applied_txn()
        if first is None:
            first = before
        bounds, cum = build_index()
        if applied_txn() == before:
            return bounds, cum, before
        pause()
    return bounds, cum, first


class LiveFeed:
    """Stream thread + fold ticker + the one lock; the glue plugs in I/O.

    subscribe(since) -> iterable of batches (raises when the stream ends)
    on_size(size) -> None, called outside the lock whenever the size grew
    """

    def __init__(
        self,
        subscribe,
        now_ticks,
        on_size,
        tick_seconds=0.01,
        log=print,
        sleep=time.sleep,
        applied_txn=None,
        catch_up_seconds=0.5,
    ):
        self._applied_txn = applied_txn
        self._catch_up = catch_up_seconds
        self.read_retries = 0
        self._subscribe = subscribe
        self._now = now_ticks
        self._on_size = on_size
        self._tick = tick_seconds
        self._log = log
        self._sleep = sleep
        self.lock = threading.RLock()
        self.index = None
        self.established = threading.Event()
        self.stopped = threading.Event()
        self._buffer = []
        self.resubscribes = 0
        self.batches = 0

    def install(self, index):
        """The index exists: replay what arrived while history was being counted."""
        with self.lock:
            self.index = index
            buffered, self._buffer = self._buffer, []
            for b, received in buffered:
                index.push(b, self._now(), received)
            size = index.size
        self._on_size(size)

    def run(self, since):
        while not self.stopped.is_set():
            try:
                for batch in self._subscribe(since):
                    received = self._now()
                    self.established.set()
                    self.batches += 1
                    with self.lock:
                        if self.index is None:
                            self._buffer.append((batch, received))
                            continue
                        grew = self.index.push(batch, self._now(), received)
                        size = self.index.size
                    if grew:
                        self._on_size(size)
                    if self.stopped.is_set():
                        return
                raise ConnectionError("subscription ended")
            except Exception as e:  # noqa: BLE001 - every end of stream is handled alike
                if self.stopped.is_set():
                    return
                self.resubscribes += 1
                self._log(f"[Live] stream ended ({type(e).__name__}: {e}); resubscribing")
                with self.lock:
                    # no folding while disconnected: rows committed meanwhile come back in
                    # the re-snapshot as pending rows instead of late ones
                    self.established.clear()
                    if self.index is None:
                        self._buffer = []  # history must be counted after the new subscription
                    else:
                        # The new subscription re-sends everything at or above the watermark
                        # (pending is rebuilt from it). QuestDB accepts no writes while it is
                        # restarting, so a reconnect after a restart misses nothing; only a
                        # row committed during a network gap AND older than the watermark
                        # would be missed.
                        self.index.reset_pending()
                        since = self.index.w
                self._sleep(1.0)

    def ticker(self):
        """Fold by wall clock between batches, so rows appear without new data."""
        while not self.stopped.is_set():
            self._sleep(self._tick)
            with self.lock:
                if self.index is None or not self.established.is_set():
                    continue
                grew = self.index.fold(self._now())
                size = self.index.size
            if grew:
                self._on_size(size)

    def read(self, offset, n, fetch_range):
        """Positions [offset, offset + n). The lock covers only planning; QuestDB I/O runs
        without it, so the stream keeps folding while a cold page loads.

        A re-read can see a row that is applied but not pushed yet (a late row whose exclusion
        is not known): its range then has more rows than its frozen count. Wait until the
        stream has caught up with the applied transaction and read again."""
        rows = None
        for attempt in range(3):
            with self.lock:
                index = self.index
                if index is None:
                    return None
                items = index.plan(offset, n)
            rows, extra, missing = index.execute(items, fetch_range)
            with self.lock:
                index.extra_rows += extra
                index.missing_rows += missing
            if not extra or self._applied_txn is None or attempt == 2:
                return rows
            self.read_retries += 1
            target = self._applied_txn()
            deadline = time.monotonic() + self._catch_up
            while time.monotonic() < deadline:
                with self.lock:
                    if index.max_seq >= target:
                        break
                time.sleep(0.002)
        return rows

    def stop(self):
        self.stopped.set()


def start_live(feed, w0, histogram, make_index, start_thread, timeout=30.0):
    """Subscribe SINCE w0, then count history exactly at F0 >= S (histogram() -> bounds, cum,
    F0: the plugin's HISTOGRAM, an MVCC-pinned count); recount if the stream had to resubscribe
    meanwhile. Returns the installed index."""
    start_thread(lambda: feed.run(w0))
    start_thread(feed.ticker)
    while True:
        if not feed.established.wait(timeout):
            raise TimeoutError("push subscription not established")
        generation = feed.resubscribes
        bounds, cum, f0 = histogram()
        if feed.resubscribes == generation and feed.established.is_set():
            index = make_index(bounds, cum, f0)
            feed.install(index)
            return index
