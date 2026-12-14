"""The shared QuestDB writer for `trades`, `orderbooks`, `bbo` and `perps_liquidity`
(feeds.yaml `books_writer: shared`).

    python -m src.ingest.books_writer

Listens on a Unix socket (BOOKS_SOCKET), decodes the frames of src/ingest/books_channel.py
and appends them to ONE QWP sender (store-and-forward spool, sender id `ingest-books`), so every
producer's rows share the same flush and the same WAL commit. Reports its own rows/s,
loop lag and rejections to `ingest_stats` as worker `<host>-books`, channels `orderbooks` / `bbo`.
Started and restarted by the supervisor; producers buffer while it is down.

Timestamps: the writer stamps every row of the three tables from ONE strictly increasing clock
(QuestDBWriter._stamp, max(now_ns, previous + 1)) when it appends the row to its sender, so the
table order is the append order and commits are append-only. The producer's receipt time travels
in the frame and is stored untouched as `receipt_timestamp`. The trade-id replay guard lives here
only (seeded for all exchanges at start): a venue replay or a producer resend after a lost
connection is dropped before it gets a stamp (a second stamp would defeat the table's DEDUP).

Delivery: a producer keeps a frame until it is acknowledged and sends the unacknowledged ones
again, flagged as resends, after a lost connection (books_channel.py). The writer acknowledges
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
connection to EOF (a producer closes its side when it exits), flush, exit; BOOKS_DRAIN_SECONDS
(default 8) bounds the wait for producers that are still connected.
"""

import asyncio
import collections
import os
import socket
import struct
import sys
import time

from src.ingest.books_channel import DEFAULT_SOCKET, FrameParser
from src.ingest.stats import Stats

try:
    from src.questdb_writer import ns_int
except ImportError:  # src/ on the path
    from questdb_writer import ns_int

_ACK = struct.Struct("<Q")
# orderbooks / bbo rows remembered for resend checks: a resend repeats at most the frames of
# about one flush window, so this only has to cover seconds (~3 min at 500 rows/s)
SEEN_BOOKS_CAPACITY = 100_000
# the restart seed of that guard: rows stamped this close to the table's newest row
SEED_BOOKS_SECONDS = 120


class ResendGuard:
    """Recent orderbooks / bbo rows by (kind, exchange, symbol, receipt ns), bounded, oldest
    evicted. A row is added when it is appended to the sender; a frame flagged as a resend is
    dropped when its key is here (it was stored before the producer lost its connection)."""

    def __init__(self, capacity=None):
        self.capacity = int(capacity or os.environ.get("QUESTDB_SEEN_BOOKS") or SEEN_BOOKS_CAPACITY)
        self._seen = collections.OrderedDict()
        self.dropped = 0

    def __contains__(self, key):
        return key in self._seen

    def __len__(self):
        return len(self._seen)

    def add(self, key):
        seen = self._seen
        seen[key] = None
        if len(seen) > self.capacity:
            seen.popitem(last=False)

    def seed(
        self,
        execute_sql,
        tables=(("book", "orderbooks"), ("bbo", "bbo"), ("liquidity", "perps_liquidity")),
        seconds=None,
    ):
        """Load the rows of the last `seconds` before each table's newest row (oldest first).
        Returns the number of keys loaded; a failure only means a resend may be stored twice."""
        seconds = int(seconds or SEED_BOOKS_SECONDS)
        rows = []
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
                print(f"[books-writer] could not seed {table} keys: {res}", flush=True)
            rows += [(kind, r[0], r[1], r[2]) for r in reversed(got or [])]
        for key in rows:
            self.add(key)
        return len(rows)


class AckHub:
    """The open connections; `ack_all` runs after every flush of the QuestDB sender.

    spool mode (default, `writer` None or writer.spooled): the flushed frames are in the
    sender's on-disk spool, so they are acknowledged at once. Without a spool they are
    acknowledged once QuestDB confirmed the flush's frame (writer.last_fsn <= acked_fsn),
    polled every `poll_s` while some are pending."""

    def __init__(self, writer=None, poll_s=0.002):
        self.sinks = set()
        self.failures = {}  # frame signature -> consecutive failed writes
        self.guard = ResendGuard()
        self.writer = writer
        self.confirm = writer is not None and not getattr(writer, "spooled", True)
        self.poll_s = poll_s
        self._pending = collections.deque()  # (fsn, [(sink, applied)])
        self._armed = False

    def ack_all(self):
        if not self.confirm:
            for s in list(self.sinks):
                s.ack()
            return
        snap = [(s, s.applied) for s in self.sinks if s.applied != s.acked]
        if not snap:
            return
        fsn = self.writer.last_fsn
        if fsn is None:  # nothing was published (every frame skipped): nothing to wait for
            for s, n in snap:
                s.ack(n)
            return
        self._pending.append((fsn, snap))
        self._poll()

    def _poll(self):
        self._armed = False
        try:
            acked = self.writer.acked_fsn()
        except Exception as e:
            print(f"[books-writer] acked_fsn failed: {e}", flush=True)
            acked = None
        while self._pending and acked is not None and acked >= self._pending[0][0]:
            for s, n in self._pending.popleft()[1]:
                s.ack(n)
        if self._pending and not self._armed:
            try:
                asyncio.get_running_loop().call_later(self.poll_s, self._poll)
                self._armed = True
            except RuntimeError:  # no loop (tests, shutdown): the next flush polls again
                pass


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

    def connection_made(self, transport):
        self.transport = transport
        self.hub.sinks.add(self)

    def connection_lost(self, exc):
        self.hub.sinks.discard(self)
        self.transport = None

    def ack(self, count=None):
        """Tell the producer how many frames are durable (default: every frame applied)."""
        count = self.applied if count is None else count
        if count > self.acked and self.transport is not None:
            self.transport.write(_ACK.pack(count))
            self.acked = count

    def _stat(self, kind):
        return {
            "book": self.books,
            "bbo": self.bbo,
            "trade": self.trades,
            "liquidity": self.liquidity,
        }[kind]

    def data_received(self, data):
        frames, err = self.parser.feed_partial(data)
        failed = False
        for kind, f in frames:
            if kind == "bad":  # undecodable body, framing intact: skip it
                self.applied += 1
                print(f"[books-writer] bad frame skipped: {f}", flush=True)
                self.books.skipped += 1
                continue
            try:
                self._apply(kind, f)
            except (ValueError, TypeError, KeyError) as e:
                # this row can never be written (bad value): skip it, do not resend it forever
                self.applied += 1
                print(f"[books-writer] row skipped: {e}", flush=True)
                self._stat(kind).skipped += 1
                continue
            except Exception as e:
                # the sender failed: this frame is NOT acknowledged. Close the connection after
                # acknowledging the frames before it; the producer resends from this one (the
                # frames after it in this chunk were not applied either)
                # A frame that keeps failing (3 times, across reconnects) is a poison row:
                # skipped, so it cannot loop forever.
                sig = (kind, f.get("exchange"), f.get("symbol"), f.get("receipt"))
                n = self.hub.failures[sig] = self.hub.failures.get(sig, 0) + 1
                if n >= 3:
                    self.hub.failures.pop(sig, None)
                    self.applied += 1
                    print(f"[books-writer] row skipped after {n} failures: {e}", flush=True)
                    self._stat(kind).skipped += 1
                    continue
                print(f"[books-writer] write failed, closing connection: {e}", flush=True)
                failed = True
                break
            self.applied += 1
        if err is not None or failed:
            # the frames before the broken one were applied: flush and ack them first, so the
            # producer does not send them again, then drop the connection
            if err is not None:
                print(f"[books-writer] bad stream, closing connection: {err}", flush=True)
            flush = getattr(self.writer, "flush", None)
            if flush is not None:
                try:
                    flush()
                except Exception as e:
                    print(f"[books-writer] flush failed: {e}", flush=True)
            if not self.hub.confirm:  # no spool: only a QuestDB confirmation acknowledges
                self.ack()
            if self.transport is not None:
                self.transport.close()

    def _apply(self, kind, f):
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
        else:
            guard = self.hub.guard
            key = (kind, f["exchange"], f["symbol"], ns_int(f["receipt"]))
            if f.get("resend") and key in guard:  # stored before the connection was lost
                guard.dropped += 1
                st.skipped += 1
                return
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


async def amain(path):
    from src.questdb_writer import QuestDBWriter

    name = f"{os.environ.get('INGEST_NAME') or socket.gethostname()}-books"
    writer = QuestDBWriter(sender_id="ingest-books")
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
    print(f"[{name}] listening on {path}", flush=True)
    stop = asyncio.Event()
    for sig in ("SIGTERM", "SIGINT"):
        import signal

        loop.add_signal_handler(getattr(signal, sig), stop.set)
    bg = [asyncio.create_task(stats.loop_lag()), asyncio.create_task(stats.run())]
    try:
        await stop.wait()
    finally:
        # stop accepting, then read what the producers still send until they close (they
        # were stopped first and close on exit); the flush below publishes all of it
        server.close()
        try:
            os.unlink(path)
        except OSError:
            pass
        await drain(hub, float(os.environ.get("BOOKS_DRAIN_SECONDS", 8)), name)
        for t in bg:
            t.cancel()
        writer.close()
        print(f"[{name}] stopped", flush=True)


def prepare(writer, hub, name="books-writer", wait_s=None, tables=None):
    """Start-up, before listening: spool confirmed, WAL applied, guards seeded. `wait_s`
    (BOOKS_START_WAIT_SECONDS, default 60) bounds each wait; past it the writer starts anyway
    and says so (a resend may then be stored twice, e.g. when QuestDB stays down)."""
    wait_s = float(wait_s or os.environ.get("BOOKS_START_WAIT_SECONDS") or 60)
    tables = tables or (
        writer.trades_table, writer.orderbooks_table, writer.bbo_table, "perps_liquidity"
    )  # fmt: skip
    t0 = time.monotonic()
    if not writer.wait_confirmed(timeout=wait_s, label=name):
        print(f"[{name}] WARNING: spool not confirmed after {wait_s:.0f} s", flush=True)
    if not wait_wal_applied(writer.execute_sql, tables, wait_s):
        print(f"[{name}] WARNING: WAL of {tables} not applied after {wait_s:.0f} s", flush=True)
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
        f"seeded {n_trades} trade ids and {n_books} orderbooks/bbo/liquidity keys",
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


async def drain(hub, seconds, name="books-writer"):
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
    path = os.environ.get("BOOKS_SOCKET") or DEFAULT_SOCKET
    try:
        import uvloop

        factory = uvloop.new_event_loop
    except ImportError:
        factory = None
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(amain(path))


if __name__ == "__main__":
    sys.exit(main())
