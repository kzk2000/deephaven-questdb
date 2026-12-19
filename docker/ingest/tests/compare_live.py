#!/usr/bin/env python3
"""Compare what two QuestDBs stored for one exchange over the same period (read-only, standard library only).

Typical use: the Rust ingest writes to a disposable QuestDB while the live Python ingest writes to the live one.

    compare_live.py --exchange COINBASE --live http://127.0.0.1:9000 --test http://127.0.0.1:39410

The window defaults to the time the test database has data for (receipt_timestamp), cut by --margin seconds at
both ends. Only SELECT statements are sent. Per table it reports:

  trades      match by (symbol, trade_id): missing on either side, price / size / side differences, exchange
              time differences. Venues without trade ids (rx-... ids) are compared by count only.
  bbo         match by (symbol, exchange_timestamp): quote differences, rows only on one side.
  orderbooks  match by (symbol, exchange_timestamp): the top --depth levels per side, rows only on one side.
  perps_liquidity  rows are matched by (symbol, second of exchange_timestamp; receipt second when it is NULL).
              A pair with the same exchange_timestamp (+-1 us) was computed from the same book message: every
              column (levels, mid, best bid / ask, spread_bps, reach, USD depth, slippage; NULL must be NULL on
              both sides) must agree within a relative 1e-9 (--liq-tol), else it is a difference. A pair with
              different exchange times was computed from different book states: only reported (median
              relative difference per column group), not counted.
  latency     timestamp (the writer's stamp) - receipt_timestamp, and receipt - exchange time, per database.

Rows within --edge seconds of the window ends are listed apart: the two services start and stop at slightly
different moments, so a row there is not a difference. Python stored times went through float seconds, so
exchange times are matched at microsecond resolution (+-1 us).
"""

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

NS = 1_000_000_000
TABLES = ("trades", "bbo", "orderbooks", "perps_liquidity")


def parse_ns(text):
    """ISO 8601 UTC text (any number of fraction digits) to integer nanoseconds."""
    m = re.fullmatch(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?Z?", text)
    if not m:
        raise ValueError(f"not a UTC timestamp: {text!r}")
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    frac = (m.group(7) or "").ljust(9, "0")[:9]
    # days from civil
    y -= mo <= 2
    era = y // 400
    yoe = y - era * 400
    doy = (153 * (mo + (-3 if mo > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    days = era * 146097 + doe - 719468
    return (((days * 24 + h) * 60 + mi) * 60 + s) * NS + int(frac)


def fmt_ns(ns):
    secs, frac = divmod(ns, NS)
    days, rem = divmod(secs, 86400)
    z = days + 719468
    era = z // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    mo = mp + (3 if mp < 10 else -9)
    y += mo <= 2
    return f"{y:04d}-{mo:02d}-{d:02d}T{rem // 3600:02d}:{rem % 3600 // 60:02d}:{rem % 60:02d}.{frac:09d}Z"


class Db:
    """One QuestDB over its REST /exec endpoint. Refuses anything but SELECT."""

    def __init__(self, url, token=None):
        self.url = url.rstrip("/")
        self.token = token

    def query(self, sql):
        if not re.match(r"\s*(select|with)\b", sql, re.I) or re.search(r";\s*\S", sql):
            raise ValueError(f"only a single SELECT is allowed: {sql[:80]}")
        params = urllib.parse.urlencode({"query": sql, "limit": "0,2000000"})
        req = urllib.request.Request(f"{self.url}/exec?{params}")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:
            raise SystemExit(f"{self.url}: HTTP {e.code}: {e.read()[:300]!r}") from None
        if "error" in body:
            raise SystemExit(f"{self.url}: {body['error']} in {sql[:120]}")
        names = [c["name"] for c in body["columns"]]
        types = [c["type"] for c in body["columns"]]
        rows = []
        for raw in body["dataset"]:
            row = {}
            for n, t, v in zip(names, types, raw):
                row[n] = parse_ns(v) if t.startswith("TIMESTAMP") and v is not None else v
            rows.append(row)
        return rows


def pct(values, q):
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, round((len(s) - 1) * q))]


def ms(ns):
    return None if ns is None else ns / 1e6


def fetch(db, table, exchange, columns, lo, hi, symbols):
    sym = "" if not symbols else " AND symbol IN (" + ",".join(f"'{s}'" for s in symbols) + ")"
    pad = 120 * NS
    sql = (
        f"SELECT {columns} FROM {table} WHERE exchange = '{exchange}'{sym}"
        f" AND timestamp >= '{fmt_ns(lo - pad)}' AND timestamp < '{fmt_ns(hi + pad)}'"
        f" AND receipt_timestamp >= '{fmt_ns(lo)}' AND receipt_timestamp < '{fmt_ns(hi)}' ORDER BY timestamp"
    )
    return db.query(sql)


def same(a, b, tol=1e-9):
    if a is None or b is None:
        return a is b
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


class Report:
    def __init__(self):
        self.lines = []
        self.differences = 0

    def add(self, text=""):
        self.lines.append(text)

    def diff(self, n=1):
        self.differences += n


def by_key(rows, key):
    out = {}
    dup = 0
    for r in rows:
        k = key(r)
        if k in out:
            dup += 1
        out[k] = r
    return out, dup


def edge_of(ns, lo, hi, edge):
    return ns - lo < edge or hi - ns < edge


def compare_trades(rep, live, test, lo, hi, edge):
    rep.add("== trades")
    rep.add(f"rows: live {len(live)}, test {len(test)}")
    if any(str(r["trade_id"]).startswith("rx-") for r in live + test):
        rep.add("trade ids are generated (rx-...): compared by count only")
        return
    a, da = by_key(live, lambda r: (r["symbol"], r["trade_id"]))
    b, db_ = by_key(test, lambda r: (r["symbol"], r["trade_id"]))
    if da or db_:
        rep.add(f"duplicate (symbol, trade_id) rows: live {da}, test {db_}")
        rep.diff(da + db_)
    only_live = [k for k in a if k not in b]
    only_test = [k for k in b if k not in a]
    e_live = [k for k in only_live if edge_of(a[k]["receipt_timestamp"], lo, hi, edge)]
    e_test = [k for k in only_test if edge_of(b[k]["receipt_timestamp"], lo, hi, edge)]
    rep.add(f"missing in test: {len(only_live) - len(e_live)} (+{len(e_live)} at the window edge)")
    rep.add(f"missing in live: {len(only_test) - len(e_test)} (+{len(e_test)} at the window edge)")
    for k in [k for k in only_live if k not in e_live][:5]:
        rep.add(f"  live only {k} at {fmt_ns(a[k]['receipt_timestamp'])}")
    for k in [k for k in only_test if k not in e_test][:5]:
        rep.add(f"  test only {k} at {fmt_ns(b[k]['receipt_timestamp'])}")
    rep.diff(len(only_live) - len(e_live) + len(only_test) - len(e_test))
    both = [k for k in a if k in b]
    bad = {"price": [], "size": [], "side": [], "size_native": [], "notional_usd": []}
    xdiff = []
    for k in both:
        x, y = a[k], b[k]
        for col in ("price", "size", "size_native", "notional_usd"):
            if not same(x[col], y[col]):
                bad[col].append((k, x[col], y[col]))
        if x["side"] != y["side"]:
            bad["side"].append((k, x["side"], y["side"]))
        if x["exchange_timestamp"] is not None and y["exchange_timestamp"] is not None:
            xdiff.append(abs(x["exchange_timestamp"] - y["exchange_timestamp"]))
    rep.add(f"matched by id: {len(both)}")
    for col, items in bad.items():
        rep.add(f"  {col} differs: {len(items)}" + (f", first {items[0]}" if items else ""))
        rep.diff(len(items))
    if xdiff:
        rep.add(f"  exchange_timestamp |diff|: max {max(xdiff)} ns, p99 {pct(xdiff, 0.99)} ns")
    sides = {}
    for k in both:
        sides[(a[k]["side"], b[k]["side"])] = sides.get((a[k]["side"], b[k]["side"]), 0) + 1
    rep.add(f"  side pairs (live, test): {dict(sorted(sides.items()))}")


def match_us(index, ts):
    """Row of a dict keyed by (symbol, microsecond) within +-1 us of ts, else None."""
    sym, ns = ts
    us = ns // 1000
    for d in (0, -1, 1):
        r = index.get((sym, us + d))
        if r is not None:
            return r
    return None


def compare_timed(rep, name, live, test, lo, hi, edge, equal, conflated=False, state=None):
    rep.add(f"== {name}")
    rep.add(f"rows: live {len(live)}, test {len(test)}")
    key = lambda r: (r["symbol"], r["exchange_timestamp"] // 1000)  # noqa: E731
    live = [r for r in live if r["exchange_timestamp"] is not None]
    test = [r for r in test if r["exchange_timestamp"] is not None]
    a, da = by_key(live, key)
    b, db_ = by_key(test, key)
    if da or db_:
        rep.add(f"several rows with one exchange time (kept the last): live {da}, test {db_}")
    only_live = [
        r for r in a.values() if match_us(b, (r["symbol"], r["exchange_timestamp"])) is None
    ]
    only_test = [
        r for r in b.values() if match_us(a, (r["symbol"], r["exchange_timestamp"])) is None
    ]
    is_edge = lambda r: edge_of(r["receipt_timestamp"], lo, hi, edge)  # noqa: E731
    el = [r for r in only_live if is_edge(r)]
    et = [r for r in only_test if is_edge(r)]
    rep.add(
        f"only in live: {len(only_live) - len(el)} (+{len(el)} at the edge); "
        f"only in test: {len(only_test) - len(et)} (+{len(et)} at the edge)"
    )
    for r in [r for r in only_live if not is_edge(r)][:3]:
        rep.add(f"  live only {r['symbol']} exch {fmt_ns(r['exchange_timestamp'])}")
    for r in [r for r in only_test if not is_edge(r)][:3]:
        rep.add(f"  test only {r['symbol']} exch {fmt_ns(r['exchange_timestamp'])}")
    if conflated:
        # each side writes the newest state at its own 50 ms phase: rows differ in time, not in content. Count a
        # row as explained when the other side stored the same state within +-250 ms.
        for label, rows, other in (("live", only_live, b), ("test", only_test, a)):
            by_sym = {}
            for o in other.values():
                by_sym.setdefault(o["symbol"], []).append((o["exchange_timestamp"], state(o)))
            hit = 0
            for r in rows:
                t, st = r["exchange_timestamp"], state(r)
                if any(
                    abs(t - u) <= 250_000_000 and st == v for u, v in by_sym.get(r["symbol"], [])
                ):
                    hit += 1
            rep.add(
                f"  {label}-only rows whose state the other side stored within 250 ms: {hit} of {len(rows)}"
            )
    else:
        rep.diff(len(only_live) - len(el) + len(only_test) - len(et))
    matched = bad = 0
    first = None
    for r in a.values():
        o = match_us(b, (r["symbol"], r["exchange_timestamp"]))
        if o is None:
            continue
        matched += 1
        why = equal(r, o)
        if why:
            bad += 1
            first = first or (r["symbol"], fmt_ns(r["exchange_timestamp"]), why)
    rep.add(f"matched: {matched}, different content: {bad}" + (f", first {first}" if first else ""))
    rep.diff(bad)


def bbo_equal(x, y):
    for col in ("bid", "bid_size", "ask", "ask_size"):
        if not same(x[col], y[col]):
            return f"{col} live {x[col]} test {y[col]}"
    return None


def book_equal(depth):
    def eq(x, y):
        for side in ("bids", "asks"):
            p, q = x[side], y[side]
            for i, name in enumerate(("price", "size")):
                u = (p[i] if p else [])[:depth]
                v = (q[i] if q else [])[:depth]
                if len(u) != len(v):
                    return f"{side} {name} levels live {len(u)} test {len(v)}"
                for n, (s, t) in enumerate(zip(u, v)):
                    if not same(s, t):
                        return f"{side} {name} level {n + 1} live {s} test {t}"
        return None

    return eq


LIQ_GROUPS = (
    ("levels", ("bid_levels", "ask_levels")),
    ("mid/best", ("mid", "best_bid", "best_ask")),
    ("spread", ("spread_bps",)),
    ("reach", ("bid_reach_bps", "ask_reach_bps")),
    (
        "depth",
        tuple(f"{s}_usd_{n}bp" for s in ("bid", "ask") for n in (1, 2, 3, 5, 10, 25, 50, 100)),
    ),
    (
        "slippage",
        tuple(
            f"{s}_slip_bps_{n}"
            for s in ("buy", "sell")
            for n in ("10k", "50k", "100k", "250k", "500k", "1m", "5m")
        ),
    ),
)
LIQ_COLUMNS = tuple(c for _, cols in LIQ_GROUPS for c in cols)


def compare_liquidity(rep, live, test, lo, hi, edge, tol):
    rep.add("== perps_liquidity (matched per symbol and second)")
    rep.add(f"rows: live {len(live)}, test {len(test)}")

    def key(r):
        t = (
            r["exchange_timestamp"]
            if r["exchange_timestamp"] is not None
            else r["receipt_timestamp"]
        )
        return (r["symbol"], t // NS)

    a, da = by_key(live, key)
    b, db_ = by_key(test, key)
    if da or db_:
        rep.add(f"several rows in one second (kept the last): live {da}, test {db_}")
    only_live = [k for k in a if k not in b]
    only_test = [k for k in b if k not in a]
    el = [k for k in only_live if edge_of(a[k]["receipt_timestamp"], lo, hi, edge)]
    et = [k for k in only_test if edge_of(b[k]["receipt_timestamp"], lo, hi, edge)]
    rep.add(
        f"only in live: {len(only_live) - len(el)} (+{len(el)} at the edge); "
        f"only in test: {len(only_test) - len(et)} (+{len(et)} at the edge) (not counted: each side's "
        f"1 s trigger and book arrival differ)"
    )
    same_state, other_state = [], []
    for k in a:
        if k in b:
            x, y = a[k], b[k]
            ex, ey = x["exchange_timestamp"], y["exchange_timestamp"]
            (
                same_state
                if ex is not None and ey is not None and abs(ex - ey) <= 1000
                else other_state
            ).append(k)
    rep.add(
        f"matched: {len(same_state)} from the same book message, {len(other_state)} from different book states"
    )
    bad = {}
    first = None
    for k in same_state:
        x, y = a[k], b[k]
        for c in LIQ_COLUMNS:
            u, v = x.get(c), y.get(c)
            if (u is None) != (v is None) or (u is not None and not same(u, v, tol)):
                bad[c] = bad.get(c, 0) + 1
                first = first or (k[0], fmt_ns(x["exchange_timestamp"]), c, u, v)
        if x["contract_type"] != y["contract_type"]:
            bad["contract_type"] = bad.get("contract_type", 0) + 1
    rep.add(
        f"  same-book rows with a differing column: tol {tol:g}; columns: {bad or 'none'}"
        + (f"; first {first}" if first else "")
    )
    rep.diff(sum(bad.values()))
    for name, cols in LIQ_GROUPS:
        rel = []
        for k in other_state:
            for c in cols:
                u, v = a[k].get(c), b[k].get(c)
                if u is not None and v is not None:
                    rel.append(abs(u - v) / max(1e-12, abs(u), abs(v)))
        if rel:
            rep.add(
                f"  different-book rows, {name}: median relative difference {pct(rel, 0.5):.3g}, "
                f"p90 {pct(rel, 0.9):.3g} over {len(rel)} values"
            )


def latency(rep, label, rows):
    stamp = [r["timestamp"] - r["receipt_timestamp"] for r in rows]
    venue = [
        r["receipt_timestamp"] - r["exchange_timestamp"]
        for r in rows
        if r.get("exchange_timestamp")
    ]
    f = lambda v, q: "-" if not v else f"{ms(pct(v, q)):.2f}"  # noqa: E731
    rep.add(
        f"  {label:<5} n={len(rows):<7} stamp-receipt ms p50 {f(stamp, 0.5)} p90 {f(stamp, 0.9)} "
        f"p99 {f(stamp, 0.99)} max {f(stamp, 1)} | receipt-exchange ms p50 {f(venue, 0.5)} p99 {f(venue, 0.99)}"
    )


def main(argv=None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--exchange", required=True, help="stored name, e.g. COINBASE")
    p.add_argument("--live", default="http://127.0.0.1:9000")
    p.add_argument("--test", required=True)
    p.add_argument("--live-token")
    p.add_argument("--test-token")
    p.add_argument(
        "--symbols", help="comma separated stored symbols (default: all of the exchange)"
    )
    p.add_argument("--start", help="window start, ISO UTC (default: first test row + margin)")
    p.add_argument("--end", help="window end, ISO UTC (default: last test row - margin)")
    p.add_argument(
        "--margin", type=float, default=5.0, help="seconds cut off both ends of the default window"
    )
    p.add_argument(
        "--edge",
        type=float,
        default=2.0,
        help="seconds at the window ends where a missing row is not counted",
    )
    p.add_argument("--depth", type=int, default=20, help="book levels compared per side")
    p.add_argument(
        "--liq-tol", type=float, default=1e-9, help="relative tolerance of perps_liquidity columns"
    )
    p.add_argument("--tables", default=",".join(TABLES))
    a = p.parse_args(argv)
    live, test = Db(a.live, a.live_token), Db(a.test, a.test_token)
    symbols = [s for s in (a.symbols or "").split(",") if s]
    tables = [t for t in a.tables.split(",") if t]

    if a.start and a.end:
        lo, hi = parse_ns(a.start), parse_ns(a.end)
    else:
        rng = test.query(
            f"SELECT min(receipt_timestamp) lo, max(receipt_timestamp) hi FROM trades WHERE exchange = '{a.exchange}'"
        )
        if not rng or rng[0]["lo"] is None:
            raise SystemExit(
                "the test database has no trades of this exchange: pass --start and --end"
            )
        lo = parse_ns(a.start) if a.start else rng[0]["lo"] + int(a.margin * NS)
        hi = parse_ns(a.end) if a.end else rng[0]["hi"] - int(a.margin * NS)
    if hi <= lo:
        raise SystemExit("empty window")
    edge = int(a.edge * NS)
    rep = Report()
    rep.add(f"exchange {a.exchange}  window {fmt_ns(lo)} .. {fmt_ns(hi)} ({(hi - lo) / NS:.0f} s)")
    cols = {
        "trades": "timestamp, symbol, price, size, side, trade_id, size_native, notional_usd, "
        "exchange_timestamp, receipt_timestamp",
        "bbo": "timestamp, symbol, bid, bid_size, ask, ask_size, exchange_timestamp, receipt_timestamp",
        "orderbooks": "timestamp, symbol, bids, asks, exchange_timestamp, receipt_timestamp",
        "perps_liquidity": "timestamp, symbol, contract_type, "
        + ", ".join(LIQ_COLUMNS)
        + ", exchange_timestamp, receipt_timestamp",
    }
    data = {}
    for t in tables:
        data[t] = (
            fetch(live, t, a.exchange, cols[t], lo, hi, symbols),
            fetch(test, t, a.exchange, cols[t], lo, hi, symbols),
        )
    if "trades" in data:
        compare_trades(rep, *data["trades"], lo, hi, edge)
    if "bbo" in data:
        compare_timed(rep, "bbo", *data["bbo"], lo, hi, edge, bbo_equal)
    if "orderbooks" in data:
        depth = a.depth

        def state(r):
            return tuple(
                tuple(tuple(side[i][:depth]) if side else () for i in (0, 1))
                for side in (r["bids"], r["asks"])
            )

        compare_timed(
            rep,
            f"orderbooks (top {depth}; conflated, rows are matched by exchange time)",
            *data["orderbooks"],
            lo,
            hi,
            edge,
            book_equal(depth),
            True,
            state,
        )
    if "perps_liquidity" in data:
        compare_liquidity(rep, *data["perps_liquidity"], lo, hi, edge, a.liq_tol)
    rep.add("== latency")
    for t, (lv, ts) in data.items():
        rep.add(f" {t}")
        latency(rep, "live", lv)
        latency(rep, "test", ts)
    rep.add(f"== {rep.differences} difference(s) outside the window edges")
    print("\n".join(rep.lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
