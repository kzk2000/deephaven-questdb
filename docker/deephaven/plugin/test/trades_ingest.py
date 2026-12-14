"""ILP/HTTP trades into QuestDB: one commit per `flush` seconds (like a client auto-flush),
`rate` rows/s, designated timestamp = wall clock when the row is created (receive time),
plus ~1% exact re-sends (must not reach Deephaven twice)."""
import os, random, sys, time, urllib.request

QDB_HTTP = os.environ.get("QDB_HTTP", "http://localhost:9000")  # QuestDB REST base URL
# refuse the stack's default (live) ports: see docker/questdb/plugin/test/_qdb.py
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../questdb/plugin/test"))
from _qdb import require_disposable  # noqa: E402

require_disposable(QDB_HTTP)


def post(body):
    while True:  # QuestDB may be restarting: retry until the batch is accepted
        try:
            urllib.request.urlopen(urllib.request.Request(QDB_HTTP + "/write", data=body, method="POST"), timeout=5).read()
            return
        except Exception:
            time.sleep(0.2)
dur, rate, flush = float(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3])
table = sys.argv[4] if len(sys.argv) > 4 else "trades_dh"
ex = ["coinbase", "kraken", "bitstamp", "deribit", "okx"]; sy = ["BTC-USD", "ETH-USD", "SOL-USD", "AVAX-USD"]
rnd = random.Random(); sent = []; n = dups = 0; buf = []
t0 = time.time(); next_flush = t0 + flush; next_row = t0
while time.time() - t0 < dur:
    now = time.time()
    while next_row <= now:
        ts = time.time_ns()
        line = f"{table},exchange={rnd.choice(ex)},symbol={rnd.choice(sy)},side=buy trade_id=\"{n}\",size={rnd.random():.6f},price={60000 + rnd.random() * 100:.2f} {ts}\n"
        buf.append(line); sent.append(line); sent = sent[-1000:]; n += 1
        if rnd.random() < 0.01:
            buf.append(rnd.choice(sent)); dups += 1
        next_row += 1.0 / rate
    if now >= next_flush and buf:
        post("".join(buf).encode())
        buf = []; next_flush += flush
    time.sleep(max(0.0, min(next_flush, next_row) - time.time()))
if buf:
    post("".join(buf).encode())
print(f"rows={n} exact_resends={dups}")
