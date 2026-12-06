#!/usr/bin/env python3
"""Soak monitor: one JSON line every 5 min for 72 h, and a trend report.

    uv run --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 scripts/soak_monitor.py
    scripts/soak_monitor.py --report            # summarise soak/*.jsonl (plain python3 is enough)

Each line (soak/soak-<date>.jsonl): per-table rows / partitions / min / max timestamp (TTL drops),
`data/questdb` size and free disk, `docker stats` (CPU, memory) and RestartCount / StartedAt per
container, QuestDB WAL lag, the push-subscription probe and the health_check result. Read-only:
queries QuestDB over REST and asks Docker for stats; nothing is sent anywhere.
"""

import argparse
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import health_check as hc  # noqa: E402

ROOT = hc.ROOT
# Expected retention, hours (table TTL); a partition is dropped once it is wholly older, so the
# oldest timestamp may reach TTL + one partition (1 h) + the drop job's delay.
TTL_HOURS = {
    "orderbooks": 1,
    "bbo": 24,
    "trades": 72,
    "orderbooks_1s": 72,
    "perps_liquidity": 72,
    "perps_liquidity_1m": 72,
    "perps_trades_10s": 48,
    "ingest_stats": 720,
}
TTL_SLACK_H = 2.0

UNITS = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3}


def to_bytes(text):
    m = re.match(r"\s*([\d.]+)\s*([A-Za-z]+)", text or "")
    return float(m.group(1)) * UNITS.get(m.group(2).upper(), 1) if m else None


def docker_state():
    """{container: {cpu_pct, mem_bytes, restarts, started_at}} (docker stats --no-stream)."""
    out = {}
    stats = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}"],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    for line in stats.splitlines():
        d = json.loads(line)
        out[d["Name"]] = {
            "cpu_pct": float(d["CPUPerc"].rstrip("%") or 0),
            "mem_bytes": to_bytes(d["MemUsage"].split("/")[0]),
        }
    if out:
        fmt = "{{.Name}} {{.RestartCount}} {{.State.StartedAt}}"
        ins = subprocess.run(
            ["docker", "inspect", "--format", fmt, *out], capture_output=True, text=True, timeout=60
        ).stdout
        for line in ins.splitlines():
            name, restarts, started = line.split()
            name = name.lstrip("/")
            if name in out:
                out[name].update(restarts=int(restarts), started_at=started)
    return out


def table_state(rest):
    out = {}
    for t in rest.rows(
        "select table_name, table_row_count, table_min_timestamp, table_max_timestamp from tables()"
    ):
        name = t["table_name"]
        try:
            p = rest.rows(f"select count() n from table_partitions('{name}')")[0]["n"]
        except Exception:  # noqa: BLE001 -- a table dropped meanwhile
            p = None
        out[name] = {
            "rows": t["table_row_count"],
            "partitions": p,
            "min_ts": t["table_min_timestamp"],
            "max_ts": t["table_max_timestamp"],
        }
    return out


def sample(url, pubsub_addr):
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    problems, snap = hc.run_check(url, pubsub_addr=pubsub_addr)
    row["health"] = {"ok": not problems, "problems": problems}
    if snap:
        row["disk"] = snap["disk"]
        row["wal"] = {
            "max_lag": max((w["lag"] for w in snap["wal"]), default=0),
            "suspended": [w["name"] for w in snap["wal"] if w["suspended"]],
        }
        row["pubsub"] = snap["pubsub"]
        try:
            row["tables"] = table_state(hc.Rest(url))
        except Exception as e:  # noqa: BLE001
            row["tables_error"] = str(e)[:200]
    try:
        row["docker"] = docker_state()
    except Exception as e:  # noqa: BLE001 -- docker missing / slow
        row["docker_error"] = str(e)[:200]
    return row


def monitor(args):
    out = Path(args.out) if args.out else ROOT / "soak" / f"soak-{datetime.now():%Y-%m-%d}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    pidfile = out.parent / "soak.pid"
    pidfile.write_text(f"{os.getpid()}\n")
    stop = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.append(1))
    end = time.time() + args.hours * 3600
    print(
        f"soak monitor pid {os.getpid()}: every {args.interval}s until "
        f"{datetime.fromtimestamp(end):%Y-%m-%d %H:%M} -> {out}",
        flush=True,
    )
    nxt = time.time()
    while not stop and time.time() < end:
        try:
            row = sample(args.url, args.pubsub)
        except Exception as e:  # noqa: BLE001 -- keep going, the gap is the finding
            row = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "error": str(e)[:300],
            }
        with open(out, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
        h = row.get("health", {})
        print(f"{row['ts']} ok={h.get('ok')} problems={len(h.get('problems', []))}", flush=True)
        nxt += args.interval
        while not stop and time.time() < min(nxt, end):
            time.sleep(min(1.0, max(0.0, nxt - time.time())))
    pidfile.unlink(missing_ok=True)
    print("soak monitor finished", flush=True)


# ---- report --------------------------------------------------------------------------------


def slope(xs, ys):
    """Least-squares slope of ys per unit of xs (None for < 2 points)."""
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    return None if den == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def epoch(s):
    return hc.parse_ts(s.replace("+00:00", "")) if s else None


def report_text(rows):
    rows = [r for r in rows if "ts" in r]
    if not rows:
        return "no samples"
    t = [epoch(r["ts"]) for r in rows]
    hours = [(x - t[0]) / 3600 for x in t]
    lines = [f"samples {len(rows)} over {hours[-1]:.1f} h ({rows[0]['ts']} .. {rows[-1]['ts']})"]
    errors = [r for r in rows if "error" in r]
    if errors:
        lines.append(f"sampling errors: {len(errors)} (last: {errors[-1]['error']})")

    pts = [
        (h, r["disk"]["data_bytes"])
        for h, r in zip(hours, rows)
        if r.get("disk", {}).get("data_bytes")
    ]
    free = [(h, r["disk"]["free_bytes"]) for h, r in zip(hours, rows) if r.get("disk")]
    if pts:
        s = slope(*zip(*pts))
        lines.append(
            f"disk data/questdb: {pts[0][1] / 1e9:.2f} -> {pts[-1][1] / 1e9:.2f} GB"
            f" (max {max(p[1] for p in pts) / 1e9:.2f}), slope "
            + (f"{s / 1e9:+.3f} GB/h" if s is not None else "n/a")
            + (f"; free {free[0][1] / 1e9:.0f} -> {free[-1][1] / 1e9:.0f} GB" if free else "")
        )

    lines.append("containers (memory slope, CPU mean, restarts):")
    names = sorted({n for r in rows for n in r.get("docker", {})})
    for n in names:
        s_ = [(h, r["docker"][n]) for h, r in zip(hours, rows) if n in r.get("docker", {})]
        mem = [(h, d["mem_bytes"]) for h, d in s_ if d.get("mem_bytes") is not None]
        ms = slope(*zip(*mem)) if len(mem) > 1 else None
        grow = ms is not None and ms * hours[-1] > 0.2 * mem[0][1] and ms * hours[-1] > 200e6
        cpu = sum(d["cpu_pct"] for _, d in s_) / len(s_)
        restarts = {d.get("restarts") for _, d in s_}
        started = {d.get("started_at") for _, d in s_}
        flag = ""
        if len(started) > 1 or len(restarts) > 1:
            flag = f"  RESTARTED (starts: {sorted(x for x in started if x)}, count {sorted(restarts, key=str)})"
        lines.append(
            f"  {n}: mem {mem[0][1] / 1e6:.0f} -> {mem[-1][1] / 1e6:.0f} MB"
            f" ({(ms or 0) / 1e6:+.1f} MB/h){' GROWING' if grow else ''}, cpu mean {cpu:.0f}%{flag}"
            if mem
            else f"  {n}: no memory data{flag}"
        )

    lines.append("TTL (oldest row age at the end vs TTL + slack, partitions min..max, rows):")
    last = next((r for r in reversed(rows) if r.get("tables")), None)
    if last:
        now = epoch(last["ts"])
        for name, d in sorted(last["tables"].items()):
            ttl = TTL_HOURS.get(name)
            if ttl is None or not d.get("min_ts"):
                continue
            age = (now - hc.parse_ts(d["min_ts"])) / 3600
            series = [r["tables"][name]["partitions"] for r in rows if name in r.get("tables", {})]
            if age > ttl + TTL_SLACK_H:
                verdict = "NOT DROPPING"
            elif hours[-1] < ttl:
                verdict = "ok so far (run shorter than TTL)"
            else:
                verdict = "ok"
            lines.append(
                f"  {name}: oldest {age:.1f} h (ttl {ttl} h) {verdict}; partitions "
                f"{min(series)}..{max(series)}, now {series[-1]}; rows {d['rows']}"
            )

    wal = [r["wal"]["max_lag"] for r in rows if "wal" in r]
    susp = sorted({x for r in rows if "wal" in r for x in r["wal"]["suspended"]})
    if wal:
        lines.append(
            f"WAL lag (txns): max {max(wal)}, last {wal[-1]}; suspended ever: {susp or 'none'}"
        )
    ps = [r["pubsub"] for r in rows if r.get("pubsub")]
    if ps:
        bad = [p for p in ps if p["ok"] is False]
        lines.append(
            f"push probe: {len(ps) - len(bad)}/{len(ps)} ok"
            + (f", last failure: {bad[-1]['detail']}" if bad else "")
        )

    counts = {}
    for r, x in zip(rows, t):
        for p in r.get("health", {}).get("problems", []):
            key = re.sub(r"\d+(\.\d+)?", "N", p)
            c = counts.setdefault(key, {"n": 0, "first": r["ts"], "last": r["ts"], "example": p})
            c["n"] += 1
            c["last"] = r["ts"]
    bad_samples = sum(1 for r in rows if r.get("health") and not r["health"]["ok"])
    lines.append(f"health: {len(rows) - bad_samples - len(errors)}/{len(rows)} samples healthy")
    for c in sorted(counts.values(), key=lambda c: -c["n"]):
        lines.append(f"  x{c['n']} {c['first']}..{c['last']}: {c['example']}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--hours", type=float, default=72)
    ap.add_argument("--interval", type=float, default=300, help="seconds between samples")
    ap.add_argument("--out", help="JSONL file (default soak/soak-<date>.jsonl)")
    ap.add_argument("--url", default=os.environ.get("QDB_HTTP", "http://localhost:9000"))
    ap.add_argument(
        "--pubsub", default="localhost:9010", help="push port probed (needs questdb SDK)"
    )
    ap.add_argument(
        "--report", nargs="*", metavar="FILE", help="summarise JSONL files (default soak/*.jsonl)"
    )
    args = ap.parse_args(argv)
    if args.report is not None:
        files = args.report or sorted(glob.glob(str(ROOT / "soak" / "soak-*.jsonl")))
        rows = []
        for f in files:
            with open(f) as fh:
                rows += [json.loads(x) for x in fh if x.strip()]
        print(report_text(rows))
        return 0
    monitor(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
