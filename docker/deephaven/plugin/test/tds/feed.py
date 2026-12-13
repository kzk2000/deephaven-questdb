"""QWP feed into test_tds_* tables: several writer threads, each with its own sender
(auto_flush_interval 50 ms, like cryptofeed), client-stamped trades (receipt time) or
server-stamped books (receipt_timestamp client side), at a total of RATE rows/s.

  python feed.py <seconds> <rate/s> [host:port] [trades|books]

Run it inside the deephaven-qdb image (its venv has the questdb SDK):
  docker run --rm --network tds_ntw -v $PWD:/t --entrypoint /opt/deephaven/venv/bin/python \
      deephaven-qdb:43.1 /t/feed.py 60 150 tds_questdb:9000 trades
"""
import random
import sys
import threading
import time

from questdb import Sender, ServerTimestamp, TimestampNanos

dur, rate = float(sys.argv[1]), float(sys.argv[2])
addr = sys.argv[3] if len(sys.argv) > 3 else "localhost:19000"
kind = sys.argv[4] if len(sys.argv) > 4 else "trades"
WRITERS = 4
EX = ["coinbase", "kraken", "bitstamp", "deribit", "okx"]
SY = ["BTC-USD", "ETH-USD", "SOL-USD", "AVAX-USD"]
FLUSH_MS = 50
counts = [0] * WRITERS


def writer(i):
    rnd = random.Random(i)
    s = Sender.from_conf(f"ws::addr={addr};auto_flush_interval={FLUSH_MS};")
    s.establish()
    per = rate / WRITERS
    t0 = time.time()
    nxt = t0
    n = 0
    while time.time() - t0 < dur:
        now = time.time()
        if nxt > now:
            time.sleep(min(nxt - now, 0.002))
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
            bids = [[px - k for k in range(20)], [rnd.random() for _ in range(20)]]
            asks = [[px + 1 + k for k in range(20)], [rnd.random() for _ in range(20)]]
            s.row("test_tds_books", symbols={"exchange": ex, "symbol": sy},
                  columns={"bids": bids, "asks": asks, "receipt_timestamp": TimestampNanos(ts)},
                  at=ServerTimestamp)
        n += 1
        s.flush_if_due() if hasattr(s, "flush_if_due") else None
    s.flush()
    s.close()
    counts[i] = n


ts = [threading.Thread(target=writer, args=(i,)) for i in range(WRITERS)]
[t.start() for t in ts]
[t.join() for t in ts]
print(f"rows={sum(counts)}")
