#!/usr/bin/env python3
"""Crossarb dashboard: quote receipt -> "Best live net edge" tile visible in a browser, read-only.

    uv run -q --no-project --with playwright python docker/e2e/crossarb_tile_latency.py \
        [--url http://localhost:10000] [--seconds 120] [--symbol BTC] [--psk KEY] [--out FILE.jsonl]

Needs the dashboard running on the server (Application Mode builds it) and a local Chrome
(--chrome, default /usr/bin/google-chrome; headless). Binds no names on the server: the page opens
the widget, and in the same page the Deephaven JS API subscribes (a session export, not a global)
to the dashboard's own pair samples `_ca_all_pairs` filtered to --symbol, which carry the sample
time (SampleTs) and the receipt times of both legs (AskTs, BidTs). The best live pair is computed
from every sample like `crossarb_lib.kpi_summary` + `ca_kpis` format it; each change of the tile's
(value, pair) is matched to the first sample that produced it (the newest such transition before
the DOM change). Also recorded: the WebSocket frame carrying the deephaven.ui `documentPatched`
that contains the new text (splits server render from browser paint) and the browser's long tasks.

All stamps are on the host clock (browser = same machine; offset measured as min-RTT/2 and
removed). Hops reported (ms): sample -> Barrage viewport in the browser (reference path),
sample -> ui patch frame, patch frame -> tile DOM, sample -> tile DOM, newest leg receipt -> tile
DOM (E2E), and the interval between tile changes (smoothness).
"""

import argparse
import bisect
import json
import time

from playwright.sync_api import sync_playwright

PAGE_JS = r"""
async ({base, symbol, psk}) => {
  window.__rec = {kpi: [], dom: [], lt: [], err: []};
  const now = () => performance.timeOrigin + performance.now();
  // ---- tile DOM changes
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
      const rec = {t: now(), text: vals[0] || '', pair: (vals[1] || '').split('  (')[0]};
      requestAnimationFrame(() => { rec.t_raf = now(); });
      window.__rec.dom.push(rec);
    }
  };
  new MutationObserver(read).observe(document.body, {subtree: true, childList: true, characterData: true});
  read();
  try {
    new PerformanceObserver(l => { for (const e of l.getEntries()) window.__rec.lt.push([e.startTime + performance.timeOrigin, e.duration]); })
      .observe({type: 'longtask', buffered: true});
  } catch (e) { window.__rec.err.push('longtask: ' + e); }
  // ---- the dashboard's pair samples over Barrage (separate client, read-only)
  const dh = (await import(base + '/jsapi/dh-core.js')).default;
  const client = new dh.CoreClient(base);
  if (psk) await client.login({type: 'io.deephaven.authentication.psk.PskAuthenticationHandler', token: psk});
  else await client.login({type: dh.CoreClient.LOGIN_TYPE_ANONYMOUS});
  const conn = await client.getAsIdeConnection();
  const src = await conn.getObject({type: 'Table', name: '_ca_all_pairs'});
  src.applyFilter([src.findColumn('Symbol').filter().eq(dh.FilterValue.ofString(symbol))]);
  const names = ['Pair', 'NetBps', 'Stale', 'SampleTs', 'AskTs', 'BidTs'];
  const cols = names.map(n => src.findColumn(n));
  const ns = v => {  // DateWrapper / number -> ns
    if (v == null) return null;
    const x = typeof v === 'number' ? v : (v.asNumber ? v.asNumber() : Number(v));
    return x > 1e17 ? x : (x > 1e14 ? x * 1e3 : x * 1e6);
  };
  const fmt = x => (x >= 0 ? '+' : '') + x.toFixed(2);  // crossarb_lib.fmt_bps (signed)
  let lastSample = null;
  src.addEventListener(dh.Table.EVENT_UPDATED, ev => {
    const t = now();
    const rows = ev.detail.rows;
    let best = null, sample = null;
    for (const r of rows) {
      const s = ns(r.get(cols[3]));
      if (s != null && (sample == null || s > sample)) sample = s;
      const net = r.get(cols[1]);
      if (r.get(cols[2]) || net == null || !isFinite(net) || net < -1e300) continue;
      if (best == null || net > best.net) best = {pair: r.get(cols[0]), net, ask: ns(r.get(cols[4])), bid: ns(r.get(cols[5]))};
    }
    if (sample == null || sample === lastSample) return;
    lastSample = sample;
    window.__rec.kpi.push(best ? {t, sample, text: fmt(best.net) + ' bp', pair: best.pair, rx: Math.max(best.ask, best.bid)} : {t, sample, text: '-', pair: '', rx: null});
  });
  src.setViewport(0, 199, cols, 100);
  return 'ok';
}
"""


def offset_ns(page, n=200):
    """browser clock - host clock, from the round trip with the smallest RTT"""
    best = None
    for _ in range(n):
        t0 = time.time_ns()
        b = page.evaluate("performance.timeOrigin + performance.now()")
        t1 = time.time_ns()
        if best is None or t1 - t0 < best[0]:
            best = (t1 - t0, b * 1e6 - (t0 + t1) / 2)
    return best


def pct(v):
    v = sorted(v)
    if not v:
        return "n=0"
    q = lambda p: v[min(len(v) - 1, int(p * len(v)))]  # noqa: E731
    return f"n={len(v):>6} p50={q(0.5):8.1f} p90={q(0.9):8.1f} p99={q(0.99):8.1f} max={v[-1]:8.1f}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:10000")
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--psk", default="")
    ap.add_argument("--chrome", default="/usr/bin/google-chrome")
    ap.add_argument("--out", default="")
    ap.add_argument("--headed", action="store_true")
    a = ap.parse_args()
    base = a.url.rstrip("/")
    frames = []  # (host ns, payload) of WebSocket frames carrying a ui document patch
    with sync_playwright() as p:
        br = p.chromium.launch(executable_path=a.chrome, headless=not a.headed)
        page = br.new_page(viewport={"width": 1600, "height": 1100})

        def on_ws(ws):
            def rx(payload):
                t = time.time_ns()
                b = payload if isinstance(payload, bytes) else payload.encode()
                if b"documentPatched" in b:
                    frames.append((t, b))

            ws.on("framereceived", rx)

        page.on("websocket", on_ws)
        q = "?name=crossarb_dashboard" + (f"&psk={a.psk}" if a.psk else "")
        page.goto(f"{base}/iframe/widget/{q}", wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(8000)
        rtt, off = offset_ns(page)
        print(f"clock offset browser-host {off / 1e6:.3f} ms (min rtt {rtt / 1e6:.3f} ms)")
        print(page.evaluate(PAGE_JS, {"base": base, "symbol": a.symbol, "psk": a.psk}))
        page.wait_for_timeout(2000)
        page.evaluate("() => { for (const k in window.__rec) window.__rec[k].length = 0; }")
        frames.clear()
        rec = {"kpi": [], "dom": [], "lt": [], "err": []}
        end = time.time() + a.seconds
        while time.time() < end:
            page.wait_for_timeout(2000)
            got = page.evaluate(
                "() => { const o = {}; for (const k in window.__rec) o[k] = window.__rec[k].splice(0); return o; }"
            )
            for k in rec:
                rec[k] += got[k]
        br.close()

    def host(t_ms):  # browser ms -> host ns
        return t_ms * 1e6 - off

    kpi = [dict(r, t=host(r["t"])) for r in rec["kpi"]]
    dom = [dict(r, t=host(r["t"]), t_raf=host(r.get("t_raf", r["t"]))) for r in rec["dom"]]
    # first sample of every (text, pair) transition
    trans, prev = {}, None
    for r in kpi:
        key = (r["text"], r["pair"])
        if key != prev:
            trans.setdefault(key, []).append(r)
        prev = key
    for v in trans.values():
        v.sort(key=lambda r: r["t"])
    frames.sort()
    ft = [t for t, _ in frames]
    hops = {k: [] for k in ("barrage", "patch", "paint", "dom", "raf", "e2e")}
    unmatched = 0
    for d in dom:
        v = trans.get((d["text"], d["pair"]))
        if not v:
            unmatched += 1
            continue
        # newest transition into this value whose sample is not after the DOM change
        cands = [r for r in v if r["sample"] <= d["t"] + 2e6]
        if not cands or d["t"] - cands[-1]["sample"] > 5e9:
            unmatched += 1
            continue
        s = cands[-1]
        hops["barrage"].append((s["t"] - s["sample"]) / 1e6)
        hops["dom"].append((d["t"] - s["sample"]) / 1e6)
        hops["raf"].append((d["t_raf"] - s["sample"]) / 1e6)
        if s["rx"]:
            hops["e2e"].append((d["t"] - s["rx"]) / 1e6)
        needle = d["text"].encode()
        i = bisect.bisect_left(ft, s["sample"])
        j = bisect.bisect_right(ft, d["t"] + 5e6)
        hit = next((frames[k][0] for k in range(i, j) if needle in frames[k][1]), None)
        if hit is not None:
            hops["patch"].append((hit - s["sample"]) / 1e6)
            hops["paint"].append((d["t"] - hit) / 1e6)
    gaps = [(b["t"] - a_["t"]) / 1e6 for a_, b in zip(dom, dom[1:])]
    lt = [x[1] for x in rec["lt"]]
    print(
        f"samples={len(kpi)} value changes in samples={sum(len(v) for v in trans.values())}"
        f" tile changes={len(dom)} matched={len(hops['dom'])} unmatched={unmatched}"
        f" ui patch frames={len(frames)} ({len(frames) / a.seconds:.1f}/s)"
    )
    rows = [
        ("sample (SampleTs) -> same sample via Barrage in the browser", hops["barrage"]),
        ("sample -> ui documentPatched frame with the new text", hops["patch"]),
        ("ui patch frame -> tile DOM", hops["paint"]),
        ("sample -> tile DOM", hops["dom"]),
        ("sample -> next animation frame (painted)", hops["raf"]),
        ("E2E newest leg receipt -> tile DOM", hops["e2e"]),
        ("interval between tile changes", gaps),
        ("browser long tasks (duration)", lt),
    ]
    for name, v in rows:
        print(f"{name:62s} {pct(v)}")
    if rec["err"]:
        print("page errors:", rec["err"][:3])
    if a.out:
        with open(a.out, "w") as f:
            for k, v in (("kpi", kpi), ("dom", dom)):
                for r in v:
                    f.write(json.dumps({"kind": k, **r}) + "\n")
            for t, b in frames:
                f.write(json.dumps({"kind": "frame", "t": t, "len": len(b)}) + "\n")


if __name__ == "__main__":
    main()
