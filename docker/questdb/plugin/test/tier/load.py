"""Two nodes, same rows: trades (same symbol order) and skew (symbols first seen in a different order on B)."""
from lib import *
DDL = "CREATE TABLE IF NOT EXISTS {t} (ts TIMESTAMP, sym SYMBOL, px DOUBLE, qty LONG, id LONG) TIMESTAMP(ts) PARTITION BY DAY WAL"
def ins(t, day, port, n=1440, symexpr=None):
    se = symexpr or "case when x % 4 = 0 then 'AAA' when x % 4 = 1 then 'BBB' when x % 4 = 2 then 'CCC' else 'DDD' end"
    x(f"INSERT INTO {t} SELECT timestamp_sequence('2026-10-{day:02d}T00:00:00Z', 60000000L) ts, {se} sym, "
      f"(x * 7 % 1000) / 10.0 + {day} px, x * 3 + {day} qty, {day} * 100000L + x id FROM long_sequence({n})", port)
for port in (A, B):
    x(DDL.format(t="trades"), port); x(DDL.format(t="skew"), port)
    for d in range(1, 19): ins("trades", d, port, 1440 if d < 18 else 600)
# skew: symbols named per day; b inserts days in reverse -> different symbol keys for the same values
for d in range(1, 19): ins("skew", d, A, 500, f"'S{d:02d}_' || (x % 3)")
for d in reversed(range(1, 19)): ins("skew", d, B, 500, f"'S{d:02d}_' || (x % 3)")
for port in (A, B):
    for t in ("trades", "skew"): wait_wal(port, t)
print(fp(A, "trades")[0], fp(B, "trades")[0])
print(fp(A, "skew")[0], fp(B, "skew")[0])
