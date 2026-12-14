#!/usr/bin/env python3
"""Browser side of the e2e checks (Playwright + the host's Chrome, headless), DISPOSABLE Deephaven only.

browser.py shots --out DIR [widgets...]     open /iframe/widget/?name=<w> (or /iframe/table/), wait for
      content, fail on an error overlay / "Error" panel text, screenshot DIR/<w>.png
browser.py kpi --out FILE --seconds N       crossarb speed: measure the browser/host clock offset (min RTT/2
      of 200 round trips), then a MutationObserver on the "Best live net edge" tile stamps
      performance.timeOrigin + performance.now() (and the next animation frame) for every change of
      its value / pair text; writes JSON lines {t_mut_ns, t_raf_ns, text, pair} on the host clock.
"""

import argparse
import json
import sys
import time

from playwright.sync_api import sync_playwright

BASE = "http://localhost:39100"
CHROME = "/usr/bin/google-chrome"

OBSERVER = r"""
() => {
  window.__kpi = [];
  const find = () => {
    for (const el of document.querySelectorAll('span, div')) {
      if (el.childElementCount === 0 && el.textContent === 'Best live net edge') return el.parentElement;
    }
    return null;
  };
  let box = null, last = '';
  const read = () => {
    if (!box || !box.isConnected) box = find();
    if (!box) return;
    const leaves = [...box.querySelectorAll('span, div')].filter(e => e.childElementCount === 0);
    const vals = leaves.map(e => e.textContent).filter(t => t !== 'Best live net edge');
    const key = vals.join('|');
    if (key !== last) {
      last = key;
      const t = performance.timeOrigin + performance.now();
      const rec = {t_mut: t, text: vals[0] || '', pair: (vals[1] || '').split('  (')[0]};
      requestAnimationFrame(() => { rec.t_raf = performance.timeOrigin + performance.now(); });
      window.__kpi.push(rec);
    }
  };
  new MutationObserver(read).observe(document.body, {subtree: true, childList: true, characterData: true});
  read();
}
"""


def offset_ns(page, n=200):
    """browser clock - host clock, from the round trip with the smallest RTT"""
    best = None
    for _ in range(n):
        t0 = time.time_ns()
        b = page.evaluate("performance.timeOrigin + performance.now()")
        t1 = time.time_ns()
        rtt = t1 - t0
        off = b * 1e6 - (t0 + t1) / 2
        if best is None or rtt < best[0]:
            best = (rtt, off)
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["shots", "kpi"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--seconds", type=float, default=300)
    ap.add_argument("widgets", nargs="*")
    a = ap.parse_args()
    with sync_playwright() as p:
        br = p.chromium.launch(executable_path=CHROME, headless=True)
        page = br.new_page(viewport={"width": 1600, "height": 1100})
        if a.mode == "shots":
            bad = 0
            for w in a.widgets:
                kind = "table" if w.startswith("table:") else "widget"
                name = w.split(":", 1)[-1]
                errs = []
                page.on("pageerror", lambda e, errs=errs: errs.append(str(e)[:200]))
                page.goto(
                    f"{BASE}/iframe/{kind}/?name={name}", wait_until="networkidle", timeout=60000
                )
                page.wait_for_timeout(12000)
                txt = page.inner_text("body")
                overlay = [
                    k
                    for k in ("Traceback", "Error:", "is not defined", "Unable to", "failed")
                    if k in txt
                ]
                n_text = len(txt.strip())
                page.screenshot(path=f"{a.out}/{name}.png", full_page=True)
                ok = not overlay and n_text > 40 or (kind == "table" and not overlay)
                bad += not ok
                print(
                    f"{'PASS' if ok else 'FAIL'} browser {kind} {name}: text_chars={n_text} error_text={overlay} pageerrors={errs[:2]} screenshot={a.out}/{name}.png",
                    flush=True,
                )
            sys.exit(1 if bad else 0)
        page.goto(
            f"{BASE}/iframe/widget/?name=crossarb_dashboard",
            wait_until="networkidle",
            timeout=60000,
        )
        page.wait_for_timeout(10000)
        rtt, off = offset_ns(page)
        print(
            f"clock offset browser-host {off / 1e6:.3f} ms (min rtt {rtt / 1e6:.3f} ms)", flush=True
        )
        page.evaluate(OBSERVER)
        end = time.time() + a.seconds
        n = 0
        with open(a.out, "w") as f:
            while time.time() < end:
                page.wait_for_timeout(2000)
                recs = page.evaluate("() => window.__kpi.splice(0, window.__kpi.length)")
                for r in recs:
                    f.write(
                        json.dumps(
                            {
                                "t_mut_ns": int(r["t_mut"] * 1e6 - off),
                                "t_raf_ns": int(r.get("t_raf", r["t_mut"]) * 1e6 - off),
                                "text": r["text"],
                                "pair": r["pair"],
                            }
                        )
                        + "\n"
                    )
                n += len(recs)
        page.screenshot(path=a.out + ".png")
        print(f"kpi changes recorded: {n}")
        br.close()


if __name__ == "__main__":
    main()
