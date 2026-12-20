"""QWP feed into test_tds_* tables: several writer threads, each with its own sender
(a flush when the oldest buffered row is FLUSH_MS old, default 50 ms, a typical client flush interval; the SDK checks its own interval only on the next append, so it is flushed here on time), client-stamped trades (receipt time) or
books with a write-time `timestamp` (receipt_timestamp client side), at a total of RATE rows/s.

  python feed.py <seconds> <rate/s> [host:port] [trades|books]

Run it inside the deephaven-qdb image (its venv has the questdb SDK):
  docker run --rm --network tds_ntw -v $PWD:/t --entrypoint /opt/deephaven/venv/bin/python \
      deephaven-qdb:43.1 /t/feed.py 60 150 tds_questdb:9000 trades
"""
import random
import sys
import threading
import time

import numpy as np
from questdb import Sender, ServerTimestamp, TimestampNanos

dur, rate = float(sys.argv[1]), float(sys.argv[2])
addr = sys.argv[3] if len(sys.argv) > 3 else "localhost:19000"
kind = sys.argv[4] if len(sys.argv) > 4 else "trades"
WRITERS = 4
EX = ["coinbase", "kraken", "bitstamp", "deribit", "okx"]
SY = ["BTC-USD", "ETH-USD", "SOL-USD", "AVAX-USD"]
FLUSH_MS = int(__import__("os").environ.get("FLUSH_MS", "50"))
counts = [0] * WRITERS


def writer(i):
    rnd = random.Random(i)
    s = Sender.from_conf(f"ws::addr={addr};auto_flush=off;")
    s.establish()
    per = rate / WRITERS
    t0 = time.time()
    nxt = t0
    first_unflushed = None
    n = 0
    while time.time() - t0 < dur:
        now = time.time()
        if first_unflushed is not None and now - first_unflushed >= FLUSH_MS / 1000.0:
            s.flush()  # the SDK checks its interval only when the next row is appended: flush on time here
            first_unflushed = None
        if nxt > now:
            time.sleep(min(nxt - now, 0.001))
            continue
        nxt += rnd.expovariate(per)  # Poisson arrivals
        ts = time.time_ns()
        ex, sy = rnd.choice(EX), rnd.choice(SY)
        if kind == "trades":
            price, size = 60000 + rnd.random() * 100, rnd.random()
            s.row("test_tds_trades",
                  symbols={"exchange": ex, "symbol": sy, "side": rnd.choice(["buy", "sell"]),
                           "size_unit": "BASE", "contract_type": "spot"},
                  columns={"price": price, "size": size, "trade_id": f"{i}-{n}",
                           "size_native": size, "contract_size": 1.0,
                           "notional_usd": price * size},
                  at=TimestampNanos(ts))
        else:
            px = 60000 + rnd.random() * 100
            bids = np.array([[px - k for k in range(20)], [rnd.random() for _ in range(20)]])
            asks = np.array([[px + 1 + k for k in range(20)], [rnd.random() for _ in range(20)]])
            s.row("test_tds_books", symbols={"exchange": ex, "symbol": sy},
                  columns={"bids": bids, "asks": asks, "receipt_timestamp": TimestampNanos(ts)},
                  at=ServerTimestamp)
        n += 1
        if first_unflushed is None:
            first_unflushed = time.time()
    s.flush()
    s.close()
    counts[i] = n


ts = [threading.Thread(target=writer, args=(i,)) for i in range(WRITERS)]
[t.start() for t in ts]
[t.join() for t in ts]
print(f"rows={sum(counts)}")
