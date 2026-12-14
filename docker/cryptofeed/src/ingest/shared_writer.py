"""The shared QuestDB writer for `trades`, `orderbooks`, `bbo` and `perps_liquidity`:
the only ingest writer (the supervisor starts it before the workers).

    python -m src.ingest.shared_writer

Listens on a Unix socket (WRITER_SOCKET), decodes the frames of src/ingest/writer_channel.py
and appends them to ONE QWP sender (store-and-forward spool, sender id `ingest-writer`), so every
producer's rows share the same flush and the same WAL commit. Reports its own rows/s,
loop lag and rejections to `ingest_stats` as worker `<host>-writer`, channels `orderbooks` / `bbo`.
Started and restarted by the supervisor; producers buffer while it is down.

Timestamps: the writer stamps every row of the three tables from ONE strictly increasing clock
(QuestDBWriter._stamp, max(now_ns, previous + 1)) when it appends the row to its sender, so the
table order is the append order and commits are append-only. The producer's receipt time travels
in the frame and is stored untouched as `receipt_timestamp`. The trade-id replay guard lives here
only (seeded for all exchanges at start): a venue replay or a producer resend after a lost
connection is dropped before it gets a stamp (a second stamp would defeat the table's DEDUP).

Delivery: a producer keeps a frame until it is acknowledged and sends the unacknowledged ones
again, flagged as resends, after a lost connection (writer_channel.py). The writer acknowledges
(one u64 per connection: frames received so far on it) once the frames are durable against its
own crash: after the flush that put them in the store-and-forward spool (QUESTDB_SF_DIR, the
default in compose), or, without a spool, once QuestDB confirmed the flush's frame (QWP FSN).

Exactly once across a hard kill (SIGKILL of this process or the container, QuestDB restart):
  - a repeated QWP frame (the SDK's reconnect replay, the spool replay after a restart: same
    bytes, same stamps) is collapsed by DEDUP on all three tables;
  - a producer resend of a frame this writer (or its killed predecessor) already stored would
    get a new stamp, so DEDUP cannot see it: it is dropped by a guard. Trades: the trade-id
    guard. orderbooks / bbo: `ResendGuard`, (kind, exchange, symbol, receipt ns) of recent
    rows, checked only for flagged frames;
  - so at start, BEFORE it accepts a producer, the writer (1) waits until QuestDB confirmed
    every frame recovered from its spool, (2) waits until the WAL of the three tables is
    applied, (3) seeds both guards from the tables. A predecessor's frames are then visible to
    the seed whether they were in QuestDB already or only in the spool.
Graceful stop (SIGTERM, after the supervisor stopped the producers): stop accepting, read every
connection to EOF (a producer closes its side when it exits), flush, exit; WRITER_DRAIN_SECONDS
(default 8) bounds the wait for producers that are still connected.
"""

import asyncio
import collections
import os
import socket
import struct
import sys
import time

from src.ingest.stats import Stats
from src.ingest.writer_channel import DEFAULT_SOCKET, FrameParser

try:
    from src.questdb_writer import batch_too_large, ns_int
except ImportError:  # src/ on the path
    from questdb_writer import batch_too_large, ns_int

_ACK = struct.Struct("<Q")
_UNKEYED = object()  # a row appended without a guard key
# orderbooks / bbo rows remembered for resend checks: a resend repeats at most the frames of
# about one flush window, so this only has to cover seconds (~3 min at 500 rows/s)
SEEN_BOOKS_CAPACITY = 100_000
# the restart seed of that guard: rows stamped this close to the table's newest row
SEED_BOOKS_SECONDS = 120


class ResendGuard:
    """Recent orderbooks / bbo / perps_liquidity rows by (kind, exchange, symbol, receipt ns),
    bounded PER KIND (`capacity` each), oldest evicted. A row is added when it is appended to
    the sender; a frame flagged as a resend is dropped when its key is here (it was stored before
    the producer lost its connection). Per kind, so a busy table (orderbooks) never evicts the
    newest keys of another (the seed loads the kinds one after the other)."""

    def __init__(self, capacity=None):
        self.capacity = int(capacity or os.environ.get("QUESTDB_SEEN_BOOKS") or SEEN_BOOKS_CAPACITY)
        self._seen = {}  # kind -> OrderedDict of keys
        self.dropped = 0

    def __contains__(self, key):
        seen = self._seen.get(key[0])
        return seen is not None and key in seen

    def __len__(self):
        return sum(len(s) for s in self._seen.values())

    def add(self, key):
        seen = self._seen.get(key[0])
        if seen is None:
            seen = self._seen[key[0]] = collections.OrderedDict()
        seen[key] = None
        if len(seen) > self.capacity:
            seen.popitem(last=False)

    def discard(self, key):
        """Forget a key (its row was discarded before it reached QuestDB)."""
        seen = self._seen.get(key[0])
        if seen is not None:
            seen.pop(key, None)

    def seed(
        self,
        execute_sql,
        tables=(("book", "orderbooks"), ("bbo", "bbo"), ("liquidity", "perps_liquidity")),
        seconds=None,
    ):
        """Load the rows of the last `seconds` before each table's newest row (oldest first).
        Returns the number of keys loaded; a failure only means a resend may be stored twice."""
        seconds = int(seconds or SEED_BOOKS_SECONDS)
        n = 0
        for kind, table in tables:
            res = execute_sql(f"SELECT max(timestamp) FROM {table}") or {}
            newest = (res.get("dataset") or [[None]])[0][0]
            if not newest:
                continue
            res = execute_sql(
                f"SELECT exchange, symbol, cast(receipt_timestamp AS LONG) FROM {table} "
                f"WHERE timestamp >= dateadd('s', -{seconds}, '{newest}'::timestamp_ns) "
                f"AND receipt_timestamp IS NOT NULL ORDER BY timestamp DESC LIMIT {self.capacity}"
            )  # newest first (a negative LIMIT is capped at 10,000 rows by QuestDB)
            got = (res or {}).get("dataset")
            if got is None:
                print(f"[shared-writer] could not seed {table} keys: {res}", flush=True)
            for r in reversed(got or []):
                self.add((kind, r[0], r[1], r[2]))
                n += 1
        return n


class AckHub:
    """The open connections; `ack_all` runs after every successful flush of the QuestDB sender.

    spool mode (default, `writer` None or writer.spooled): the flushed frames are in the
    sender's on-disk spool, so they are acknowledged at once. Without a spool they are
    acknowledged once QuestDB confirmed the flush's frame (writer.last_fsn <= acked_fsn),
    polled while some are pending: every `poll_s` (2 ms), backing off to `max_poll_s` (100 ms)
    while nothing is confirmed (an outage). Pending entries are coalesced per FSN and bounded
    (`MAX_PENDING`: the oldest two merge, which only delays an ack, never advances one).

    Also keeps what poison detection and a discarded SDK buffer need: `failures` (bounded LRU of
    frame signature -> failed writes), `ok_since_failure` (some row() succeeded since the last
    failure) and `unflushed` (the rows appended since the last good flush, with the sink and the
    guard key of each)."""

    MAX_PENDING = 256
    MAX_FAILURES = 1024

    def __init__(self, writer=None, poll_s=0.002, max_poll_s=0.1):
        self.sinks = set()
        self.failures = collections.OrderedDict()  # frame signature -> failed writes (LRU)
        self.ok_since_failure = True
        self.unflushed = []  # (sink, kind, key) of rows appended since the last good flush
        self.guard = ResendGuard()
        self.writer = writer
        self.confirm = writer is not None and not getattr(writer, "spooled", True)
        self.poll_s = poll_s
        self.max_poll_s = max_poll_s
        self._delay = poll_s
        self._pending = collections.deque()  # (fsn, {sink: applied})
        self._armed = False

    def ack_all(self):
        self.unflushed.clear()  # flushed: in the spool, or published and awaiting confirmation
        if not self.confirm:
            for s in list(self.sinks):
                s.ack()
            return
        snap = {s: s.applied for s in self.sinks if s.applied != s.acked}
        if not snap:
            return
        fsn = self.writer.last_fsn
        if fsn is None:  # nothing was published (every frame skipped): nothing to wait for
            for s, n in snap.items():
                s.ack(n)
            return
        if not self._pending:
            self._delay = self.poll_s  # a new wait starts fast
        if self._pending and self._pending[-1][0] == fsn:
            self._pending[-1][1].update(snap)  # same frame: one entry, newest counts
        else:
            self._pending.append((fsn, snap))
        if len(self._pending) > self.MAX_PENDING:
            _, older = self._pending.popleft()
            newer = self._pending[0][1]
            for s, n in older.items():
                newer[s] = max(n, newer.get(s, 0))
        self._check()
        self._arm()

    def _check(self):
        """Acknowledge every pending entry QuestDB has confirmed; True if any was."""
        try:
            acked = self.writer.acked_fsn()
        except Exception as e:
            print(f"[shared-writer] acked_fsn failed: {e}", flush=True)
            acked = None
        progressed = False
        while self._pending and acked is not None and acked >= self._pending[0][0]:
            for s, n in self._pending.popleft()[1].items():
                s.ack(n)
            progressed = True
        return progressed

    def _arm(self):
        if self._pending and not self._armed:
            try:
                asyncio.get_running_loop().call_later(self._delay, self._poll)
                self._armed = True
            except RuntimeError:  # no loop (tests, shutdown): the next flush polls again
                pass

    def _poll(self):
        self._armed = False
        if self._check():
            self._delay = self.poll_s
        else:
            self._delay = min(self._delay * 2, self.max_poll_s)
        self._arm()

    def note_failure(self, sig):
        """Count a failed write of the frame `sig` toward poison, but only when the sender
        wrote some row since the previous failure: a sender that fails on every row (spool
        full, closed, ...) says nothing about this frame. Returns the frame's count."""
        if not self.ok_since_failure:
            return self.failures.get(sig, 0)
        self.ok_since_failure = False
        n = self.failures.pop(sig, 0) + 1
        self.failures[sig] = n
        while len(self.failures) > self.MAX_FAILURES:
            self.failures.popitem(last=False)
        return n

    def discard_unflushed(self, writer):
        """The SDK discarded its buffer (BatchTooLarge): none of the rows appended since the
        last good flush reached the spool or QuestDB. Forget their guard keys (so their resends
        are written) and drop the connections that sent them WITHOUT acknowledging, so every
        producer resends its unacknowledged frames. Returns the number of rows."""
        rows = self.unflushed
        self.unflushed = []
        sinks = set()
        for sink, kind, key in rows:
            sinks.add(sink)
            if kind == "trade":
                writer.forget_trade(key)
            else:
                self.guard.discard(key)
        for sink in sinks:
            sink.abort()
        return len(rows)


class Sink(asyncio.Protocol):
    def __init__(self, writer, stats, hub=None):
        self.writer, self.stats = writer, stats
        self.hub = hub or AckHub()
        self.parser = FrameParser()
        self.books = stats.channel("orderbooks")
        self.bbo = stats.channel("bbo")
        self.trades = stats.channel("trades")
        self.liquidity = stats.channel("perps_liquidity")
        self.transport = None
        self.applied = 0  # frames handled on this connection (the producer's numbering)
        self.acked = 0
        self.aborted = False  # never acknowledge again (rows of it were discarded)

    def connection_made(self, transport):
        self.transport = transport
        self.hub.sinks.add(self)

    def connection_lost(self, exc):
        self.hub.sinks.discard(self)
        self.transport = None

    def ack(self, count=None):
        """Tell the producer how many frames are durable (default: every frame applied)."""
        if self.aborted:
            return
        count = self.applied if count is None else count
        if count > self.acked and self.transport is not None:
            self.transport.write(_ACK.pack(count))
            self.acked = count

    def abort(self):
        """Close without a further ack: the producer resends everything unacknowledged."""
        if self.aborted:
            return
        self.aborted = True
        self.hub.sinks.discard(self)
        if self.transport is not None:
            self.transport.close()

    def _stat(self, kind):
        return {
            "book": self.books,
            "bbo": self.bbo,
            "trade": self.trades,
            "liquidity": self.liquidity,
        }[kind]

    def data_received(self, data):
        if self.aborted:
            return
        frames, err = self.parser.feed_partial(data)
        failed = False
        for kind, f in frames:
            if kind == "bad":  # undecodable body, framing intact: skip it
                self.applied += 1
                print(f"[shared-writer] bad frame skipped: {f}", flush=True)
                self.books.skipped += 1
                continue
            try:
                key = self._apply(kind, f)
            except (ValueError, TypeError, KeyError) as e:
                # this row can never be written (bad value): skip it, do not resend it forever
                self.applied += 1
                print(f"[shared-writer] row skipped: {e}", flush=True)
                self._stat(kind).skipped += 1
                continue
            except Exception as e:
                note = getattr(self.writer, "note_error", None)
                if note is not None and note(e):
                    # Terminal rejection (e.g. a schema mismatch): the SDK connection writes
                    # nothing more, for any table. Nothing of this connection is acknowledged;
                    # watch_terminal() ends the process and the supervisor starts a new writer
                    print(f"[shared-writer] terminal QuestDB rejection: {e}", flush=True)
                    self.abort()
                    return
                if batch_too_large(e) == "row":  # this row alone does not fit in a frame
                    self.applied += 1
                    print(f"[shared-writer] row skipped (too large): {e}", flush=True)
                    self._stat(kind).skipped += 1
                    continue
                if batch_too_large(e) == "discarded":
                    # the SDK dropped the rows buffered before this one: not in the spool, not
                    # in QuestDB. No connection that contributed is acknowledged; all resend
                    n = self.hub.discard_unflushed(self.writer)
                    print(
                        f"[shared-writer] sender discarded {n} buffered rows ({e}); "
                        "their connections close unacknowledged and resend",
                        flush=True,
                    )
                    self.abort()
                    return
                # the sender failed: this frame is NOT acknowledged. Close the connection; the
                # frames before it are acknowledged by the flush below (after_flush), the
                # producer resends from this one (the frames after it in this chunk were not
                # applied either). A frame that keeps failing while the sender writes other
                # rows (3 times, across reconnects) is a poison row: skipped, so it cannot loop
                # forever. A sender failing on every row never makes a frame poison.
                sig = (kind, f.get("exchange"), f.get("symbol"), f.get("receipt"))
                n = self.hub.note_failure(sig)
                if n >= 3:
                    self.hub.failures.pop(sig, None)
                    self.applied += 1
                    print(f"[shared-writer] row skipped after {n} failures: {e}", flush=True)
                    self._stat(kind).skipped += 1
                    continue
                print(f"[shared-writer] write failed, closing connection: {e}", flush=True)
                failed = True
                break
            self.applied += 1
            if key is not None:
                self._track(kind, key)
        if err is not None or failed:
            # the frames before the broken one were applied: flush them, so the producer does
            # not send them again, then drop the connection. Only a flush that succeeded
            # acknowledges (after_flush -> hub.ack_all); if it raised, the rows may still be
            # only in the SDK buffer, so nothing is acknowledged and the producer resends
            if err is not None:
                print(f"[shared-writer] bad stream, closing connection: {err}", flush=True)
            flush = getattr(self.writer, "flush", None)
            if flush is not None:
                try:
                    flush()
                except Exception as e:
                    note = getattr(self.writer, "note_error", None)
                    if note is not None:
                        note(e)
                    print(f"[shared-writer] flush failed, nothing acknowledged: {e}", flush=True)
            if self.transport is not None:
                self.transport.close()

    def _track(self, kind, key):
        """Remember a row appended to the sender until the next good flush (a discarded SDK
        buffer must forget its guard key). Rows the SDK published on its own (its row-count or
        byte trigger inside row()) are no longer buffered: trimmed by the buffer's row count."""
        hub = self.hub
        hub.ok_since_failure = True
        if key is _UNKEYED:
            return
        hub.unflushed.append((self, kind, key))
        buffered = getattr(self.writer, "buffered_rows", None)
        n = buffered() if buffered is not None else None
        if n is not None and n < len(hub.unflushed):
            del hub.unflushed[: len(hub.unflushed) - n]

    def _apply(self, kind, f):
        """Append one row. Returns its guard key when a row was appended (_UNKEYED for a row
        without one), None when nothing was (a replay or a resend dropped by a guard)."""
        w = self.writer
        st = self._stat(kind)
        st.msgs += 1
        if f["exchange_ts"]:
            st.delay(f["receipt"] - f["exchange_ts"])
        if kind == "trade":
            ok = w.write_trade_row(
                f["exchange"], f["symbol"], f["side"], f["price"], f["size"], f["trade_id"],
                f["exchange_ts"], f["receipt"], f["size_native"], f["contract_size"],
                f["notional_usd"], f["size_unit"], f["contract_type"],
            )  # fmt: skip
            if ok is False:
                st.skipped += 1
                return None
            st.rows += 1
            tid = f["trade_id"]
            return (f["exchange"], f["symbol"], str(tid)) if tid else _UNKEYED
        guard = self.hub.guard
        key = (kind, f["exchange"], f["symbol"], ns_int(f["receipt"]))
        if f.get("resend") and key in guard:  # stored before the connection was lost
            guard.dropped += 1
            st.skipped += 1
            return None
        if kind == "liquidity":
            ok = w.write_liquidity_row(
                "perps_liquidity",
                {
                    "exchange": f["exchange"],
                    "symbol": f["symbol"],
                    "contract_type": f["contract_type"],
                },
                f["columns"],
                f["exchange_ts"],
                f["receipt"],
            )
        elif kind == "book":
            ok = w.write_orderbook_arrays(
                f["exchange"], f["symbol"], f["bids"], f["asks"], f["receipt"],
                f["exchange_ts"],
            )  # fmt: skip
        else:
            ok = w.write_bbo(
                f["exchange"], f["symbol"], f["bid"], f["bid_size"], f["ask"], f["ask_size"],
                f["exchange_ts"], f["receipt"],
            )  # fmt: skip
        guard.add(key)
        if ok is False:
            st.skipped += 1
        else:
            st.rows += 1
        return key


TERMINAL_EXIT_CODE = 3


async def watch_terminal(writer, on_terminal, poll_s=0.2):
    """Call on_terminal(message) once the writer's QWP connection got a Terminal rejection
    (reported by the SDK's error handler or seen in row() / flush()). The connection then fails
    every later row of every table, also after the cause is fixed, so the process must end:
    the supervisor starts a new writer (backoff 1 s doubling to 60 s), whose new connection
    replays the spool; the producers resend every unacknowledged frame. A cause that persists
    (the table's schema still wrong) repeats this at the backoff."""
    while getattr(writer, "terminal_error", None) is None:
        await asyncio.sleep(poll_s)
    on_terminal(writer.terminal_error)


async def amain(path):
    from src.questdb_writer import QuestDBWriter

    name = f"{os.environ.get('INGEST_NAME') or socket.gethostname()}-writer"
    writer = QuestDBWriter(sender_id="ingest-writer")
    hub = AckHub(writer)
    writer.after_flush = hub.ack_all  # rows are durable (spool) or pending confirmation
    # nothing is accepted before the guards can see every row a predecessor stored: see the
    # module docstring ("exactly once")
    prepare(writer, hub, name)  # blocking on purpose: nothing may be accepted before it
    stats = Stats(name, "all", 0, writer, interval=float(os.environ.get("STATS_SECONDS", 10)))
    loop = asyncio.get_running_loop()
    tmp = f"{path}.{os.getpid()}"
    if os.path.exists(tmp):
        os.unlink(tmp)
    # bind a private name, then rename over the public one: producers never see a missing or
    # half-created socket, and a stale file from a killed predecessor is replaced
    server = await loop.create_unix_server(lambda: Sink(writer, stats, hub), path=tmp, backlog=128)
    os.replace(tmp, path)
    ino = os.stat(path).st_ino  # ours; a newer writer may replace it before we exit
    print(f"[{name}] listening on {path}", flush=True)
    stop = asyncio.Event()
    for sig in ("SIGTERM", "SIGINT"):
        import signal

        loop.add_signal_handler(getattr(signal, sig), stop.set)

    def on_terminal(message):
        # like a crash (spool and producer backlogs are built for it): no drain, no flush
        print(
            f"[{name}] QuestDB rejected the connection terminally ({message}): no row of any "
            f"table can be written on it; exiting ({TERMINAL_EXIT_CODE}) so the supervisor "
            "starts a new writer",
            flush=True,
        )
        server.close()
        unlink_if_ours(path, ino)
        os._exit(TERMINAL_EXIT_CODE)

    bg = [
        asyncio.create_task(stats.loop_lag()),
        asyncio.create_task(stats.run()),
        asyncio.create_task(watch_terminal(writer, on_terminal)),
    ]
    try:
        await stop.wait()
    finally:
        # stop accepting, then read what the producers still send until they close (they
        # were stopped first and close on exit); the flush below publishes all of it
        server.close()
        unlink_if_ours(path, ino)
        await drain(hub, float(os.environ.get("WRITER_DRAIN_SECONDS", 8)), name)
        for t in bg:
            t.cancel()
        writer.close()
        print(f"[{name}] stopped", flush=True)


def unlink_if_ours(path, ino):
    """Remove the socket file only if it is still the one this writer bound (same inode): a
    newer writer that already replaced it keeps its socket."""
    try:
        if os.stat(path).st_ino == ino:
            os.unlink(path)
    except OSError:
        pass


def prepare(writer, hub, name="shared-writer", wait_s=None, tables=None):
    """Start-up, before listening: spool confirmed, WAL applied, guards seeded. `wait_s`
    (WRITER_START_WAIT_SECONDS, default 60) bounds each wait; past it the writer starts anyway
    and says so (a resend may then be stored twice, e.g. when QuestDB stays down)."""
    wait_s = float(wait_s or os.environ.get("WRITER_START_WAIT_SECONDS") or 60)
    tables = tables or (
        writer.trades_table, writer.orderbooks_table, writer.bbo_table, "perps_liquidity"
    )  # fmt: skip
    t0 = time.monotonic()
    if not writer.wait_confirmed(timeout=wait_s, label=name):
        print(f"[{name}] WARNING: spool not confirmed after {wait_s:.0f} s", flush=True)
    if not wait_wal_applied(writer.execute_sql, tables, wait_s):
        print(f"[{name}] WARNING: WAL of {tables} not applied after {wait_s:.0f} s", flush=True)
    # the clock starts above every stamp already stored (a host clock behind the previous
    # writer's newest stamp would otherwise put new rows below max(timestamp): late, O3)
    newest = writer.seed_stamp(tables)
    # the only replay guard of trades: every exchange, before the first frame is stamped
    n_trades = writer.seed_seen_trades()
    n_books = hub.guard.seed(
        writer.execute_sql,
        (
            ("book", writer.orderbooks_table),
            ("bbo", writer.bbo_table),
            ("liquidity", "perps_liquidity"),
        ),
    )
    print(
        f"[{name}] ready in {time.monotonic() - t0:.2f} s: spool confirmed, WAL applied, "
        f"seeded {n_trades} trade ids and {n_books} orderbooks/bbo/liquidity keys, "
        f"stamps start above {newest}",
        flush=True,
    )


def wait_wal_applied(execute_sql, tables, timeout, poll_s=0.1, stable_polls=2):
    """Until every table's WAL is applied up to a sequencer txn that held still for
    `stable_polls` polls (a killed predecessor's last frame may still be committing).
    True when settled; False after `timeout` seconds."""
    names = ",".join(f"'{t}'" for t in tables)
    sql = f"SELECT name, writerTxn, sequencerTxn FROM wal_tables() WHERE name IN ({names})"
    end = time.monotonic() + timeout
    last, same = None, 0
    while True:
        rows = (execute_sql(sql) or {}).get("dataset")
        if rows is not None:
            seq = {r[0]: r[2] for r in rows}
            applied = all(r[1] >= r[2] for r in rows)
            same = same + 1 if seq == last else 0
            last = seq
            if applied and same >= stable_polls:
                return True
        if time.monotonic() >= end:
            return False
        time.sleep(poll_s)


async def drain(hub, seconds, name="shared-writer"):
    """Wait until every connection has been read to EOF (or `seconds` passed)."""
    end = time.monotonic() + seconds
    while hub.sinks and time.monotonic() < end:
        await asyncio.sleep(0.02)
    if hub.sinks:
        print(f"[{name}] {len(hub.sinks)} connections still open after {seconds:.0f} s", flush=True)
        for s in list(hub.sinks):
            if s.transport is not None:
                s.transport.close()


def main():
    path = os.environ.get("WRITER_SOCKET") or DEFAULT_SOCKET
    try:
        import uvloop

        factory = uvloop.new_event_loop
    except ImportError:
        factory = None
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(amain(path))


if __name__ == "__main__":
    sys.exit(main())
