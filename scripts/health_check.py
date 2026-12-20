#!/usr/bin/env python3
"""Health check of the running stack: one line per problem, exit 1 if there is any.

Standard library + HTTP to QuestDB's REST port (`QDB_HTTP`, default http://localhost:9000).
Nothing is sent anywhere unless `--webhook URL` is given (a JSON POST, only when unhealthy).

    python3 scripts/health_check.py                 # make health
    python3 scripts/health_check.py --json
    python3 scripts/health_check.py --pubsub        # also a short SUBSCRIBE bbo on :9010
    python3 scripts/health_check.py --set age.bbo.KRAKEN=5 --set lag_p99_ms=1   # force problems

The :9010 probe needs the QuestDB SDK (QWP over WebSocket); without it the probe is skipped:
    uv run --no-project --with questdb==6.1.0 --with pyarrow==26.0.0 scripts/health_check.py --pubsub

Checks: freshness per (table, venue) against `config/feeds.yaml` (+ `config/exchanges/`),
`ingest_stats` counters (rejections / discarded / resent grew, loop lag), QuestDB WAL lag,
suspended tables, materialized view status and age, write amplification of the tables the shared
writer's stamps / period refresh keep at ~1, free disk and size of `data/questdb`.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "questdb"

# The venues, tables and freshness limits come from config/feeds.yaml and config/exchanges/*.yaml
# (FEEDS_CONFIG_DIR overrides the folder), read by the same module as the notebooks. PyYAML is
# needed: `make health` passes it to uv.
sys.path.insert(0, str(ROOT / "data" / "deephaven" / "notebooks" / "lib"))
import feeds_config  # noqa: E402


def load_config(path=None, exchanges=None):
    """The ingest configuration: `path`, else $FEEDS_CONFIG_DIR, else the repository's config/."""
    path = path or os.environ.get(feeds_config.ENV_DIR) or ROOT / "config"
    return feeds_config.load(path, exchanges)


DEFAULTS = {
    "counter_window_min": 5,  # rejections / discarded / resent growth looked at over this window
    "lag_p99_ms": 50,  # mean of one source's loop-lag p99 samples in the window
    "stats_stale_s": 60,  # ingest_stats is written every 10 s
    "wal_lag_txn": 1000,  # sequencerTxn - writerTxn (~60 commits/s in total)
    "write_amp_p99": 10,  # per table: --set write_amp_p99.<table>=N
    "write_amp_p90": 10,  # judged at any sample count; per table: write_amp_p90.<table>=N
    # the histogram restarts with QuestDB: below this many commits p99 is the single worst one
    "write_amp_min_samples": 500,
    "disk_free_pct": 10,
    "disk_free_gb": 20,
    "data_gb": 10,  # a held CHECKPOINT grew 2 GB to 42 GB (docs/performance.md)
    "pubsub_timeout_s": 8,
}
# Newest bucket start of each view, in seconds behind the server clock. The ingest triggers the refreshes, so
# a view can stop while its status stays "valid". Normal: bucket length + refresh interval + delay.
VIEW_AGES = {"orderbooks_1s": 60, "perps_trades_10s": 90, "perps_liquidity_1m": 180}
# the writer stamps trades, orderbooks, bbo and perps_liquidity from one clock (commits
# append in order); the views stay watched for the period-refresh fix.
WRITE_AMP_TABLES = [
    "trades",
    "orderbooks",
    "bbo",
    "perps_liquidity",
    "orderbooks_1s",
    "perps_trades_10s",
]


# ---- configuration -------------------------------------------------------------------------


def orderbooks_enabled(value):
    """Same values as the ingest service reads for INGEST_ORDERBOOKS (docker/ingest/README.md)."""
    return str("1" if value is None else value).strip().lower() not in ("0", "false", "no", "off")


def container_orderbooks_env(container="ingest"):
    """INGEST_ORDERBOOKS of the running container, or None (docker absent, not running, unset)."""
    try:
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", container],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception:  # noqa: BLE001 -- best effort, silent
        return None
    for line in out.splitlines():
        if line.startswith("INGEST_ORDERBOOKS="):
            return line.split("=", 1)[1]
    return None


def resolve_orderbooks(mode="auto", env=None, container_value=None):
    """True when orderbooks must be flowing: --orderbooks on|off, else the running container's
    value, else the host environment, else the default (on)."""
    if mode in ("on", "off"):
        return mode == "on"
    if container_value is not None:
        return orderbooks_enabled(container_value)
    env = os.environ if env is None else env
    return orderbooks_enabled(env.get("INGEST_ORDERBOOKS"))


def expected_ages(config, overrides=None, orderbooks=True):
    """{(table, venue): max age in s} for every feed the configuration says must be flowing."""
    ages = config.freshness_limits()
    if not orderbooks:
        ages = {k: v for k, v in ages.items() if k[0] != "orderbooks"}
    for key, val in (overrides or {}).items():
        if key.startswith("age."):
            _, table, venue = key.split(".", 2)
            ages[(table, venue)] = float(val)
    return ages


# ---- collection ----------------------------------------------------------------------------


def parse_ts(s):
    """ISO timestamp with up to nanosecond digits -> epoch seconds."""
    if s is None:
        return None
    s = s.rstrip("Z")
    head, _, frac = s.partition(".")
    dt = datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return dt.timestamp() + (float("0." + frac) if frac else 0.0)


class Rest:
    def __init__(self, base, timeout=15):
        self.base, self.timeout = base.rstrip("/"), timeout

    def rows(self, sql):
        url = self.base + "/exec?" + urllib.parse.urlencode({"query": sql})
        with urllib.request.urlopen(url, timeout=self.timeout) as r:
            d = json.loads(r.read())
        if "error" in d:
            raise RuntimeError(f"{sql}: {d['error']}")
        names = [c["name"] for c in d.get("columns", [])]
        return [dict(zip(names, row)) for row in d.get("dataset", [])]


def dir_size(path):
    if not path.exists():
        return None
    try:
        # .pre-restore-*: the old database `make restore` moves aside, not data of the running one
        out = subprocess.run(
            ["du", "-sk", "--exclude=.pre-restore-*", str(path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return int(out.stdout.split()[0]) * 1024
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def probe_pubsub(addr, timeout, table="bbo"):
    """SUBSCRIBE <table> on the pub/sub port: a batch within `timeout` s.

    {"ok": True/False, "detail": ..., "seconds": ...}; ok None = skipped (SDK missing)."""
    try:
        import pyarrow  # noqa: F401
        import questdb
    except ImportError:
        return {"ok": None, "detail": "skipped: questdb / pyarrow not installed", "seconds": None}
    out = {}

    def run():
        try:
            db = questdb.connect(f"ws::addr={addr};")
            with db.query(f"SUBSCRIBE {table}") as result:
                for rb in result.iter_arrow():
                    if rb.num_rows:
                        out["rows"] = rb.num_rows
                        break
        except Exception as e:  # noqa: BLE001 -- the error text is the finding
            out["error"] = str(e)[:200]

    t0 = time.time()
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    took = round(time.time() - t0, 2)
    if "rows" in out:
        return {"ok": True, "detail": f"first batch {out['rows']} rows", "seconds": took}
    if "error" in out:
        return {"ok": False, "detail": out["error"], "seconds": took}
    return {"ok": False, "detail": f"no batch within {timeout} s", "seconds": took}


COUNTERS = ("rejections", "discarded", "resent")


def counter_growth(rows):
    """Growth of the cumulative `ingest_stats` counters per worker / channel over `rows` (oldest first).

    The counters start at 0 with each ingest process, so max - min over a window shows growth that
    predates a restart. Sum the increases between consecutive rows instead; a value below the one
    before is a restart and counts from 0 (everything it holds happened since the restart).
    Returns one dict per worker / channel: the three counters, `lag_p99_ms` (mean) and `last` (parsed)."""
    groups = {}
    for r in rows:
        g = groups.setdefault(
            (r["worker"], r.get("channel")),
            {
                "worker": r["worker"],
                "channel": r.get("channel"),
                "prev": {},
                "lags": [],
                "last": None,
            }
            | dict.fromkeys(COUNTERS, None),
        )
        for k in COUNTERS:
            v = r.get(k)
            if v is None:
                continue
            before = g["prev"].get(k)
            if before is None:
                g[k] = g[k] or 0  # the first row of the window is the baseline
            else:
                g[k] += v - before if v >= before else v
            g["prev"][k] = v
        if r.get("loop_lag_p99_ms") is not None:
            g["lags"].append(r["loop_lag_p99_ms"])
        g["last"] = parse_ts(r["timestamp"])
    out = []
    for g in groups.values():
        lags = g.pop("lags")
        g.pop("prev")
        g["lag_p99_ms"] = sum(lags) / len(lags) if lags else None
        out.append(g)
    return out


def collect(base, cfg, pubsub_addr=None, data_dir=DATA_DIR):
    """Everything the evaluation needs, from QuestDB, the filesystem and (optionally) :9010."""
    rest = Rest(base)
    snap = {"time": time.time(), "errors": []}
    snap["now"] = parse_ts(rest.rows("select now() n")[0]["n"])  # the server's clock
    snap["latest"] = {}
    for table in ("trades", "orderbooks", "bbo", "perps_liquidity"):
        rows = rest.rows(
            f"select exchange, timestamp from {table} latest on timestamp partition by exchange"
        )
        snap["latest"][table] = {r["exchange"]: parse_ts(r["timestamp"]) for r in rows}
    win = int(cfg["counter_window_min"])
    snap["counters"] = counter_growth(
        rest.rows(
            "select worker, channel, rejections, discarded, resent, loop_lag_p99_ms, timestamp "
            f"from ingest_stats where timestamp > dateadd('m', -{win}, now()) order by timestamp"
        )
    )
    snap["wal"] = [
        {
            "name": r["name"],
            "suspended": bool(r["suspended"]),
            "lag": (r["sequencerTxn"] or 0) - (r["writerTxn"] or 0),
            "error": r["errorMessage"] or r["errorTag"] or "",
        }
        for r in rest.rows("select * from wal_tables()")
    ]
    snap["views"] = [
        {"name": r["view_name"], "status": r["view_status"], "reason": r["invalidation_reason"]}
        for r in rest.rows(
            "select view_name, view_status, invalidation_reason from materialized_views()"
        )
    ]
    for v in snap["views"]:
        if v["name"] in VIEW_AGES:
            newest = rest.rows(f"select max(timestamp) t from {v['name']}")
            v["last"] = parse_ts(newest[0]["t"]) if newest else None
    snap["tables"] = rest.rows(
        "select table_name, table_write_amp_p90, table_write_amp_p99, table_write_amp_count, "
        "table_suspended from tables()"
    )
    free = shutil.disk_usage(data_dir if Path(data_dir).exists() else ROOT)
    snap["disk"] = {
        "free_bytes": free.free,
        "total_bytes": free.total,
        "data_bytes": dir_size(Path(data_dir)),
    }
    snap["pubsub"] = probe_pubsub(pubsub_addr, cfg["pubsub_timeout_s"]) if pubsub_addr else None
    return snap


# ---- evaluation (pure) ---------------------------------------------------------------------


def _who(row):
    """`worker/channel` of an ingest_stats row: counters are cumulative per `worker` AND channel (the
    ingest writes one row per pair: `ingest` = the writer, the others = one per exchange)."""
    return f"{row['worker']}/{row['channel']}" if row.get("channel") else row["worker"]


def evaluate(snap, cfg, ages):
    """Problems (one line each) from a snapshot, the thresholds and {(table, venue): max age}."""
    problems = []
    now = snap["now"]

    for (table, venue), limit in sorted(ages.items()):
        ts = snap["latest"].get(table, {}).get(venue)
        if ts is None:
            problems.append(f"freshness: {table}/{venue} has no rows")
        elif now - ts > limit:
            problems.append(
                f"freshness: {table}/{venue} newest row {now - ts:.0f}s old (> {limit:g}s)"
            )

    counters = snap.get("counters", [])
    newest = max((c["last"] for c in counters if c.get("last")), default=None)
    if newest is None or now - newest > cfg["stats_stale_s"]:
        age = "no rows" if newest is None else f"{now - newest:.0f}s old"
        problems.append(
            f"ingest_stats: newest row {age} (> {cfg['stats_stale_s']:g}s): ingest down?"
        )
    for c in counters:
        for key in ("rejections", "discarded", "resent"):
            if (c.get(key) or 0) > 0:
                problems.append(
                    f"counters: {_who(c)} {key} +{c[key]:g} in the last {cfg['counter_window_min']:g} min"
                )
        lag = c.get("lag_p99_ms")
        if lag is not None and lag > cfg["lag_p99_ms"]:
            problems.append(
                f"loop lag: {_who(c)} p99 {lag:.0f} ms (> {cfg['lag_p99_ms']:g}), saturated"
            )

    for w in snap.get("wal", []):
        if w["suspended"]:
            problems.append(f"wal: {w['name']} suspended {w['error']}".rstrip())
        elif w["lag"] > cfg["wal_lag_txn"]:
            problems.append(
                f"wal: {w['name']} apply lag {w['lag']} txns (> {cfg['wal_lag_txn']:g})"
            )
    for t in snap.get("tables", []):
        if t.get("table_suspended") and not any(
            w["name"] == t["table_name"] and w["suspended"] for w in snap.get("wal", [])
        ):
            problems.append(f"tables: {t['table_name']} suspended")
    for v in snap.get("views", []):
        if v["status"] not in ("valid", "refreshing"):
            problems.append(f"view: {v['name']} status {v['status']} {v['reason'] or ''}".rstrip())
        limit = cfg.get(f"view_age.{v['name']}", VIEW_AGES.get(v["name"]))
        if limit is None or "last" not in v:
            continue
        if v["name"] == "orderbooks_1s" and not any(t == "orderbooks" for t, _ in ages):
            continue  # INGEST_ORDERBOOKS=0: nothing to refresh from
        if v["last"] is None:
            problems.append(f"view: {v['name']} has no rows")
        elif now - v["last"] > limit:
            problems.append(
                f"view: {v['name']} newest bucket {now - v['last']:.0f}s old (> {limit:g}s), not refreshed?"
            )
    watch = cfg.get("write_amp_tables", WRITE_AMP_TABLES)
    for t in snap.get("tables", []):
        name = t["table_name"]
        if name not in watch:
            continue
        n = t.get("table_write_amp_count")
        for q in ("p90", "p99"):
            amp = t.get(f"table_write_amp_{q}")
            if amp is None:
                continue
            if q == "p99" and n is not None and n < cfg["write_amp_min_samples"]:
                continue  # p99 of a few commits is the maximum: one late merge after a restart
            limit = cfg.get(f"write_amp_{q}.{name}", cfg[f"write_amp_{q}"])
            if amp > limit:
                problems.append(
                    f"write amp: {name} {q} {amp:.1f} (> {limit:g}), "
                    "writer-stamp / period-refresh regression?"
                )

    d = snap["disk"]
    pct = 100.0 * d["free_bytes"] / d["total_bytes"] if d["total_bytes"] else 100.0
    free_gb = d["free_bytes"] / 1e9
    if pct < cfg["disk_free_pct"] or free_gb < cfg["disk_free_gb"]:
        problems.append(
            f"disk: {free_gb:.1f} GB free ({pct:.1f}%), limits {cfg['disk_free_gb']:g} GB / {cfg['disk_free_pct']:g}%"
        )
    if d.get("data_bytes") is not None and d["data_bytes"] / 1e9 > cfg["data_gb"]:
        problems.append(
            f"disk: data/questdb is {d['data_bytes'] / 1e9:.1f} GB (> {cfg['data_gb']:g} GB): CHECKPOINT held?"
        )

    p = snap.get("pubsub")
    if p is not None and p["ok"] is False:
        problems.append(f"pubsub: SUBSCRIBE bbo on :9010 failed: {p['detail']}")
    return problems


# ---- command line --------------------------------------------------------------------------


def parse_sets(items):
    out = {}
    for item in items or []:
        key, sep, val = item.partition("=")
        if not sep:
            raise SystemExit(f"--set expects key=value, got {item!r}")
        out[key.strip()] = val.strip()
    return out


def build_config(overrides):
    cfg = dict(DEFAULTS)
    for k, v in overrides.items():
        if k in cfg:
            cfg[k] = float(v)
        elif k.startswith(("write_amp_p90.", "write_amp_p99.", "view_age.")):
            cfg[k] = float(v)
        elif not k.startswith("age."):
            raise SystemExit(
                f"unknown threshold {k!r}; known: {', '.join(sorted(cfg))}, age.<table>.<VENUE>, "
                "view_age.<view>, write_amp_p90|p99.<table>"
            )
    return cfg


def run_check(base, overrides=None, pubsub_addr=None, orderbooks=True, config=None):
    """-> (problems, snapshot). A QuestDB that cannot be queried is itself a problem."""
    overrides = overrides or {}
    cfg = build_config(overrides)
    ages = expected_ages(config or load_config(), overrides, orderbooks)
    try:
        snap = collect(base, cfg, pubsub_addr)
    except Exception as e:  # noqa: BLE001 -- unreachable server / bad reply
        return [f"questdb: cannot query {base}: {e}"], None
    return evaluate(snap, cfg, ages), snap


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default=os.environ.get("QDB_HTTP", "http://localhost:9000"))
    ap.add_argument(
        "--pubsub",
        nargs="?",
        const="localhost:9010",
        metavar="HOST:PORT",
        help="also probe the push port (default localhost:9010)",
    )
    ap.add_argument(
        "--set",
        action="append",
        metavar="KEY=VALUE",
        help="threshold, e.g. lag_p99_ms=80, wal_lag_txn=500, age.bbo.<VENUE>=10",
    )
    ap.add_argument(
        "--config",
        metavar="DIR",
        help="folder with feeds.yaml and exchanges/ (default $FEEDS_CONFIG_DIR, else config/)",
    )
    ap.add_argument(
        "--orderbooks",
        choices=("on", "off", "auto"),
        default="auto",
        help="expect orderbooks rows (auto: INGEST_ORDERBOOKS of the running ingest "
        "container, else the host environment, else on)",
    )
    ap.add_argument(
        "--ingest-container",
        default=os.environ.get("INGEST_CONTAINER", "ingest"),
        metavar="NAME",
        help="container --orderbooks auto inspects (env INGEST_CONTAINER; default ingest): "
        "name a side stack's, e.g. e2e-ingest, so it does not read the live one",
    )
    ap.add_argument("--json", action="store_true", help="JSON output")
    ap.add_argument("--webhook", metavar="URL", help="POST the JSON result here when unhealthy")
    args = ap.parse_args(argv)

    cont = container_orderbooks_env(args.ingest_container) if args.orderbooks == "auto" else None
    books_on = resolve_orderbooks(args.orderbooks, container_value=cont)
    problems, snap = run_check(
        args.url, parse_sets(args.set), args.pubsub, books_on, load_config(args.config)
    )
    result = {
        "ok": not problems,
        "time": datetime.now(timezone.utc).isoformat(),
        "problems": problems,
        "info": [] if books_on else ["orderbooks ingest is switched off: freshness not checked"],
    }
    if args.json:
        result["snapshot"] = snap
        print(json.dumps(result, indent=2, default=str))
    else:
        for i in result["info"]:
            print(f"INFO {i}")
        for p in problems:
            print(f"PROBLEM {p}")
        if not problems:
            print("OK: all checks passed")
    if problems and args.webhook:
        req = urllib.request.Request(
            args.webhook,
            data=json.dumps({k: result[k] for k in ("ok", "time", "problems")}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # noqa: BLE001
            print(f"webhook failed: {e}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
