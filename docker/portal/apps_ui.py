"""Pages for published apps: the catalog (/apps) and the full-screen viewer (/apps/<name>)."""

import html
import json
import time

STYLE = """
:root{--bg:#f4f5f8;--panel:#fff;--line:#e3e6ee;--fg:#141821;--mut:#5d6578;--acc:#0a6fd6;--ok:#13895b;--warn:#a86a00;--bad:#c62828}
@media (prefers-color-scheme: dark){:root{--bg:#0f1115;--panel:#171a21;--line:#262b36;--fg:#e8eaf0;--mut:#8b93a7;--acc:#4fb3ff;--ok:#3ccf91;--warn:#f5b041;--bad:#ff6b6b}}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}
a{color:var(--acc)}code{font-size:12px}
.btn{display:inline-block;border:1px solid var(--line);border-radius:8px;padding:6px 12px;font-size:13px;cursor:pointer;
text-decoration:none;background:var(--panel);color:var(--fg)}.btn.primary{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--mut)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--mut)}.running .dot{background:var(--ok)}
.starting .dot{background:var(--warn)}.error .dot{background:var(--bad)}
"""

CATALOG_STYLE = (
    STYLE
    + """
main{max-width:980px;margin:0 auto;padding:28px 16px}h1{font-size:22px;margin:0}
.top{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:6px;flex-wrap:wrap}
.sub{color:var(--mut);margin:0 0 20px}
.app{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin-bottom:12px}
.app h2{font-size:16px;margin:0 6px 0 0;display:inline}.meta{color:var(--mut);font-size:12.5px;margin-top:4px}
.row{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px;align-items:center}.row form{margin:0;display:flex;gap:6px}
input,select{padding:6px 8px;border-radius:8px;border:1px solid var(--line);background:transparent;color:var(--fg);font-size:13px}
pre{white-space:pre-wrap;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px;font-size:12px;
max-height:220px;overflow:auto;color:var(--bad)}
details{margin-top:10px}summary{cursor:pointer;color:var(--mut);font-size:13px}
.msg{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--acc);border-radius:8px;padding:10px 12px;margin-bottom:14px}
.empty{color:var(--mut);padding:30px 0;text-align:center}
"""
)


def state_label(st):
    s = st.get("state")
    return {
        "running": "running",
        "starting": "starting...",
        "error": "error in notebook",
        "stopped": "stopped",
        "absent": "not deployed",
    }.get(s, s)


def _ts(t):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t)) + " UTC" if t else ""


def catalog_page(user, summaries, can_publish, msg="", chat=False, publish_name=""):
    e = html.escape
    mine = [s for s in summaries if s["owner"] == user]
    shared = [s for s in summaries if s["owner"] != user]
    selected = next((s for s in mine if s["name"] == publish_name), None) if can_publish else None

    def card(s):
        st = s["status"]
        fields = ", ".join(f["name"] for f in st.get("fields", [])) or "-"
        out = [
            f'<div class="app"><div><h2>{e(s["title"])}</h2><span class="pill {e(st["state"])}"><span class="dot">'
            f"</span>{e(state_label(st))}</span></div>",
            f'<div class="meta">{e(s["name"])} · by {e(s["owner"])} · v{s.get("version") or "-"} · shows {e(fields)}'
            + (f" · {e(s['description'])}" if s.get("description") else "")
            + "</div>",
        ]
        out.append('<div class="row">')
        if st["state"] in ("running", "starting"):
            out.append(f'<a class="btn primary" href="/apps/{e(s["name"])}">Open</a>')
        if s["can_manage"]:
            n = e(s["name"])
            if can_publish and s["owner"] == user:
                out.append(f'<a class="btn" href="/apps?publish={n}#publish">Publish update</a>')
            for action, label in (
                (("restart", "Restart"), ("stop", "Stop"))
                if st["state"] not in ("stopped", "absent")
                else (("start", "Start"),)
            ):
                out.append(
                    f'<form method="post" action="/apps/{n}/{action}"><button class="btn">{label}</button></form>'
                )
            out.append(f'<a class="btn" href="/apps/{n}/logs">Logs</a>')
            if len(s["versions"]) > 1:
                opts = "".join(
                    f'<option value="{v["n"]}"{" selected" if v["n"] == s["version"] else ""}>v{v["n"]} · '
                    f"{e(_ts(v['created']))}{' · ' + e(v['notes']) if v.get('notes') else ''}</option>"
                    for v in reversed(s["versions"])
                )
                out.append(
                    f'<form method="post" action="/apps/{n}/rollback"><select name="version">{opts}</select>'
                    f'<button class="btn">Run this version</button></form>'
                )
            out.append(
                f'<form method="post" action="/apps/{n}/settings"><input name="viewers" size="34" '
                f'placeholder="group:quant, user:bob, all" value="{e(", ".join(s["viewers"]))}">'
                f'<button class="btn">Set viewers</button></form>'
            )
            out.append(
                f'<form method="post" action="/apps/{n}/delete" onsubmit="return confirm(\'Delete {n} and all '
                f'its versions?\')"><button class="btn">Delete</button></form>'
            )
        out.append("</div>")
        if st.get("error"):
            out.append(
                f"<details open><summary>Error in the app server</summary><pre>{e(st['error'])}</pre></details>"
            )
        if s.get("needs_tables"):
            out.append(
                '<div class="meta">No QuestDB tables detected for this version: republish with tables=</div>'
            )
        if st.get("reason") and st["state"] in ("stopped", "absent"):
            out.append(f'<div class="meta">Stopped: {e(st["reason"])}</div>')
        out.append("</div>")
        return "".join(out)

    publish = ""
    if can_publish:
        values = selected or {}
        name = e(values.get("name") or "")
        notebook = e(values.get("notebook") or "")
        title = e(values.get("title") or "")
        viewers = e(", ".join(values.get("viewers") or []))
        heading = "Publish an update" if selected else "Publish a notebook"
        publish = (
            f"""<details id="publish"{" open" if selected else ""}><summary>{heading}</summary>
<form method="post" action="/apps/publish" class="row">
<input name="name" aria-label="App name" value="{name}" placeholder="name, e.g. btc-desk" required pattern="[a-z][a-z0-9-]{{1,30}}[a-z0-9]">
<input name="notebook" aria-label="Notebook file" value="{notebook}" placeholder="notebook, e.g. desk.py" required>
<input name="title" aria-label="App title" value="{title}" placeholder="title (optional)">
<input name="viewers" aria-label="Viewers" value="{viewers}" placeholder="viewers: group:quant, all">
<button class="btn primary">Publish</button></form>
"""
            + (
                '<p class="meta">Publishing creates a new version from your saved notebook. '
                '<a href="/apps#publish">Publish a different notebook</a></p>'
                if selected
                else ""
            )
            + """
<div class="meta">The notebook runs in its own always-on server with your QuestDB access; viewers see its top-level
tables, figures and ui components; the console is disabled for them (this is not a full sandbox: the
shared key is also a Deephaven login)."""
            + (
                ' Or ask Claude in the chat: "publish my desk notebook '
                'as btc-desk for group quant".'
                if chat
                else ""
            )
            + "</div></details>"
        )
    body = [
        '<main><div class="top"><h1>Published apps</h1><a class="btn" href="/">Back to the portal</a></div>'
        '<p class="sub">Always-on notebooks shared as live pages, like persistent queries.</p>'
    ]
    if msg:
        body.append(f'<div class="msg">{e(msg)}</div>')
    body.append(
        "<h3>Yours</h3>" + ("".join(card(s) for s in mine) or '<div class="empty">None yet.</div>')
    )
    body.append(publish)
    if shared:
        body.append("<h3>Shared with you</h3>" + "".join(card(s) for s in shared))
    body.append("</main>")
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
        f'content="width=device-width,initial-scale=1"><title>Published apps</title><style>{CATALOG_STYLE}'
        f"</style></head><body>{''.join(body)}</body></html>"
    ).encode()


VIEWER = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__</title><style>__STYLE__
html,body{height:100%}body{display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:12px;padding:8px 14px;border-bottom:1px solid var(--line);background:var(--panel);flex-wrap:wrap}
header b{font-size:15px}.tabs{display:flex;gap:4px;flex-wrap:wrap;flex:1}
.tab{border:0;background:transparent;color:var(--mut);padding:6px 10px;border-radius:8px;cursor:pointer;font-size:13px}
.tab.on{background:var(--bg);color:var(--fg);font-weight:600}
#views{flex:1;position:relative}iframe{position:absolute;inset:0;width:100%;height:100%;border:0;display:none}
iframe.on{display:block}.note{margin:auto;padding:40px;color:var(--mut);text-align:center}
.note pre{text-align:left;white-space:pre-wrap;color:var(--bad);font-size:12px;max-width:900px}
</style></head><body><header><b id="title"></b><span class="pill" id="state"><span class="dot"></span><span></span></span>
<div class="tabs" id="tabs"></div><span class="pill" id="by"></span><a class="btn" href="/apps">All apps</a></header>
<div id="views"></div>
<script>
const CFG = __CFG__;
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// hand the app's shared key only to the app's own origin (the iframe asks for login options)
window.addEventListener('message', e => {
  if (e.origin !== CFG.origin || !e.data || e.data.message !== 'io.deephaven.message.LoginOptions.request') return;
  e.source.postMessage({id: e.data.id, payload: {type: 'io.deephaven.authentication.psk.PskAuthenticationHandler', token: CFG.psk}}, e.origin);
});
document.getElementById('title').textContent = CFG.title;
document.getElementById('by').textContent = 'by ' + CFG.owner + (CFG.version ? ' · v' + CFG.version : '');
const st = document.getElementById('state'); st.className = 'pill ' + CFG.state; st.lastChild.textContent = CFG.stateLabel;
const views = document.getElementById('views'), tabs = document.getElementById('tabs');
function show(name){
  for (const t of tabs.children) t.classList.toggle('on', t.dataset.n === name);
  for (const f of views.children) f.classList.toggle('on', f.dataset.n === name);
  let f = [...views.children].find(x => x.dataset.n === name);
  if (!f) { f = document.createElement('iframe'); f.dataset.n = name; f.className = 'on';
    f.src = CFG.origin + '/iframe/widget/?name=' + encodeURIComponent(name) + '&authProvider=parent'; views.appendChild(f); }
  history.replaceState(null, '', '?view=' + encodeURIComponent(name));
}
if (CFG.state === 'running' && CFG.fields.length) {
  for (const fd of CFG.fields) { const b = document.createElement('button'); b.className = 'tab'; b.dataset.n = fd.name;
    b.textContent = fd.name; b.onclick = () => show(fd.name); tabs.appendChild(b); }
  const want = new URLSearchParams(location.search).get('view');
  show(CFG.fields.some(f => f.name === want) ? want : CFG.fields[0].name);
} else {
  views.innerHTML = '<div class="note">' + esc(CFG.message) + (CFG.error ? '<pre>' + esc(CFG.error) + '</pre>' : '') + '</div>';
  if (CFG.state === 'starting') setTimeout(() => location.reload(), 4000);
}
</script></body></html>"""


def viewer_page(cfg):
    blob = json.dumps(cfg).replace("<", "\\u003c")
    return (
        VIEWER.replace("__STYLE__", STYLE)
        .replace("__TITLE__", html.escape(cfg["title"]))
        .replace("__CFG__", blob)
    ).encode()
