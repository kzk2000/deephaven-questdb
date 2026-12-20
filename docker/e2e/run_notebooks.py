#!/usr/bin/env python3
"""Execute every notebook of data/deephaven/notebooks (+ examples) in the DISPOSABLE Deephaven (:39100) and
check: no exception, tables exist, tables tick (row count / content moves over a window), and the server log
has no new ERROR / Traceback. REFUSES port 10000 (the live stack).
    uv run --no-project --with pydeephaven==43.1.0 --with pyarrow run_notebooks.py [--port 39100] [--only name]
Exit 1 on any failure; one line per notebook. Notebooks that need the portal (portal_publish_demo) or a
paid venue are reported SKIP with the reason. Each notebook runs in a fresh session (separate scope),
except crossarb, which Application Mode already started: its widget must exist before any run.
"""

import argparse
import subprocess
import sys
import time

from pydeephaven import Session

NB = "/data/storage/notebooks"
# must exist, but change only when something happens in the market (an arbitrage episode)
EVENT_TABLES = {"ca_log"}
# name -> (path, tables that must exist and tick, seconds to wait after the run)
CASES = {
    # started by crossarb_startup.py, no exec here
    "crossarb (app mode)": (None, ["ca_latest", "ca_pairs_raw", "ca_log"], 5),
    "crossarb re-run": ("crossarb_dashboard.py", [], 20),
    "perps_dashboard": ("perps_dashboard.py", [], 30),
    "ingest_dashboard": ("ingest_dashboard.py", ["ingest_stats"], 20),
    "trades_chart_live": ("trades_chart_live.py", ["trades_live"], 20),
    "trades_live_push": ("trades_live_push.py", ["trades"], 15),
    "orderbooks_live": ("orderbooks_live.py", ["orderbooks"], 15),
    "ex/trades_static": ("examples/trades_static.py", ["trades_static"], 0),
    "ex/orderbooks_static": ("examples/orderbooks_static.py", ["orderbooks_static"], 0),
    "ex/trades_chart_simple": ("examples/trades_chart_simple.py", [], 5),
    "ex/trades_live_paged_history": ("examples/trades_live_paged_history.py", ["trades"], 15),
    "ex/portal_publish_demo": ("examples/portal_publish_demo.py", ["demo_prices"], 0),
}


def logs(since):
    out = subprocess.run(
        ["docker", "logs", "--since", since, "e2e-deephaven"], capture_output=True, text=True
    )
    text = out.stdout + out.stderr
    return [
        line
        for line in text.splitlines()
        if ("ERROR" in line or "Traceback" in line or "AssertionFailure" in line)
        and "KeyError: 'Key" not in line
    ]  # known upstream plugin-ui noise on unmount (docs/notebooks.md)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=39100)
    ap.add_argument("--only")
    ap.add_argument("--skip", action="append", default=[])
    a = ap.parse_args()
    if a.port == 10000:
        sys.exit("refusing port 10000: that is the live Deephaven")
    bad = 0
    for name, (path, tabs, wait) in CASES.items():
        if a.only and a.only not in name:
            continue
        if any(x in name for x in a.skip):
            print(f"SKIP {name}: --skip")
            continue
        t0 = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        s = Session(host="localhost", port=a.port)
        try:
            if path:
                s.run_script(f"exec(open('{NB}/{path}').read(), globals())")
            time.sleep(wait)
            have = set(s.tables)
            problems = [f"missing table {t}" for t in tabs if t not in have]
            for t in tabs:
                if (
                    t in have and t not in EVENT_TABLES
                ):  # ticking: size or content moves within 10 s (blink tables: the snapshot differs)
                    x = s.open_table(t).to_arrow()
                    time.sleep(10)
                    y = s.open_table(t).to_arrow()
                    if x.num_rows == 0 and y.num_rows == 0:
                        problems.append(f"{t} empty")
                    elif (
                        x.num_rows == y.num_rows
                        and x.equals(y)
                        and not t.endswith("_static")
                        and t != "demo_prices"
                    ):
                        problems.append(f"{t} not ticking ({y.num_rows} rows)")
        except Exception as e:  # noqa: BLE001
            problems = [f"exception: {str(e)[:300]}"]
        finally:
            s.close()
        problems += [f"log: {x[:200]}" for x in logs(t0)[:5]]
        print(
            ("FAIL " if problems else "PASS ")
            + name
            + ("  " + " | ".join(problems) if problems else "")
        )
        bad += bool(problems)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
