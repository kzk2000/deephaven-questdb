"""HTML of the portal's own pages (login, home, Connect Claude, OAuth consent, errors)."""

import html
import json
import time

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Deephaven · QuestDB</title>
{refresh}<style>
:root{{--bg:#0f1115;--card:#171a21;--line:#262b36;--fg:#e8eaf0;--mut:#8b93a7;--acc:#4fb3ff;--ok:#3ccf91;--warn:#f5b041;--bad:#ff6b6b}}
@media (prefers-color-scheme: light){{:root{{--bg:#f4f5f8;--card:#fff;--line:#e3e6ee;--fg:#141821;--mut:#5d6578;--acc:#0a6fd6;--ok:#13895b;--warn:#a86a00;--bad:#c62828}}}}
*{{box-sizing:border-box}}body{{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg);
min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px}}
.card{{width:100%;max-width:560px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px}}
h1{{font-size:20px;margin:0 0 4px}}.sub{{color:var(--mut);margin:0 0 22px;font-size:14px}}
label{{display:block;font-size:13px;color:var(--mut);margin:14px 0 6px}}
input{{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:transparent;color:var(--fg);font-size:15px}}
button,.btn{{display:inline-block;border:0;border-radius:8px;padding:10px 16px;font-size:15px;font-weight:600;cursor:pointer;text-decoration:none;
background:var(--acc);color:#fff}}.wide{{width:100%;margin-top:20px;text-align:center}}
.ghost{{background:transparent;color:var(--fg);border:1px solid var(--line);font-weight:500}}
.row{{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}}.row form{{margin:0}}
.status{{display:flex;align-items:center;gap:10px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;margin:6px 0 4px}}
.dot{{width:10px;height:10px;border-radius:50%;background:var(--mut)}}.ready .dot{{background:var(--ok)}}.starting .dot{{background:var(--warn)}}
.err{{color:var(--bad);font-size:14px;margin-top:12px}}.meta{{color:var(--mut);font-size:13px;margin-top:14px}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}}td{{padding:6px 4px;border-top:1px solid var(--line)}}
code{{font-size:12px}}
</style></head><body><main class="card">{body}</main></body></html>"""


def page(body, refresh=None):
    r = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return PAGE.format(body=body, refresh=r).encode()


def login_page(error="", next_url=""):
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    nxt = f'<input type="hidden" name="next" value="{html.escape(next_url)}">' if next_url else ""
    return page(f"""<h1>Deephaven on QuestDB</h1><p class="sub">Sign in to open your own Deephaven server.</p>
<form method="post" action="/login">{nxt}<label for="u">User</label><input id="u" name="user" autocomplete="username" autofocus required>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button class="wide" type="submit">Sign in</button></form>{err}""")


def error_page(message, back=False):
    """A failed action; `message` is escaped."""
    link = '<a class="btn ghost" href="/">Back</a>' if back else ""
    return page(f'<h1>Error</h1><p class="err">{html.escape(message)}</p>{link}')


def not_found_page(detail="", link=""):
    return page(f"<h1>Not found</h1>{detail}{link}")


def no_access_page(message, logout_url):
    out = f'<a class="btn ghost" href="{html.escape(logout_url)}">Sign out</a>'
    return page(
        f'<h1>No access</h1><p class="err">{html.escape(message)}</p><div class="row">{out}</div>'
    )


def cannot_connect_page(message):
    return page(f'<h1>Cannot connect</h1><p class="err">{html.escape(message)}</p>')


def home_page(
    *, user, u, st, link, auth, logout_url, servers, chat_enabled, mcp_enabled, apps_enabled
):
    """The signed-in home: server state and controls, Claude links, and (admins) all servers.
    `u` is the User, `st` the server status, `link` the sign-in URL (state ready only),
    `servers` Servers.all_servers() (admins only; else ignored)."""
    state = st["state"]
    label = {
        "ready": "Running",
        "starting": "Starting… (about 20 s)",
        "stopped": "Stopped",
        "absent": "Not created yet",
    }[state]
    if state == "ready":
        shown = link.split("?")[0]
        main = (
            '<a class="btn wide" href="/open" target="_blank" rel="noopener">Open Deephaven</a>'
            f'<p class="meta">Your server: <code>{html.escape(shown)}</code><br>'
            + (
                f'<a href="#" onclick="navigator.clipboard.writeText({html.escape(json.dumps(link))});this.textContent=\'Link copied\';return false">'
                "Copy sign-in link</a> · anyone with this link works in your server, with your data access.</p>"
                if auth == "local"
                else "Only you (and administrators) can open it, after signing in.</p>"
            )
        )
    elif state == "starting":
        main = ""
    else:
        main = '<form method="post" action="/server/start"><button class="wide">Start my server</button></form>'
    ctl = []
    if state in ("ready", "starting"):
        ctl.append(
            '<form method="post" action="/server/restart"><button class="ghost">Restart</button></form>'
        )
        ctl.append(
            '<form method="post" action="/server/stop"><button class="ghost">Stop</button></form>'
        )
    if auth == "proxy":
        ctl.append(f'<a class="btn ghost" href="{html.escape(logout_url)}">Sign out</a>')
    else:
        ctl.append(
            '<form method="post" action="/logout"><button class="ghost">Sign out</button></form>'
        )
    groups = ", ".join(u.groups) or "none"
    exp = st.get("token_exp")
    meta = (
        f"QuestDB groups: <b>{html.escape(groups)}</b> · {html.escape(u.mem)} RAM · {u.cpus:g} CPU"
    )
    if exp:
        meta += f"<br>Data access token renews automatically (current one valid until {time.strftime('%H:%M UTC', time.gmtime(exp))})."
    admin = ""
    if u.is_admin:
        rows = "".join(
            f"<tr><td>{html.escape(s['user'] or '?')}</td><td>{html.escape(s['status'] or '')}</td><td>"
            + (
                f'<form method="post" action="/admin/stop"><input type="hidden" name="user" value="{html.escape(s["user"])}">'
                f'<button class="ghost" style="padding:4px 10px;font-size:13px">Stop</button></form>'
                if s["state"] == "running"
                else ""
            )
            + "</td></tr>"
            for s in servers
        )
        admin = f'<p class="meta"><b>All servers</b></p><table>{rows}</table>'
    claude = ""
    if apps_enabled and not (chat_enabled or mcp_enabled):
        claude = '<div class="row"><a class="btn ghost" href="/apps">Published apps</a></div>'
    if chat_enabled or mcp_enabled:
        links = []
        if chat_enabled:
            links.append('<a class="btn" href="/chat">Chat with Claude</a>')
        if mcp_enabled:
            links.append('<a class="btn ghost" href="/connect">Connect Claude Desktop / Code</a>')
        if apps_enabled:
            links.append('<a class="btn ghost" href="/apps">Published apps</a>')
        claude = (
            '<p class="meta"><b>Claude</b>: describe what you want; Claude writes the notebooks, runs them in '
            'your server and shows the live tables.</p><div class="row">'
            + "".join(links)
            + "</div>"
        )
    body = f"""<h1>Hi {html.escape(user)}</h1><p class="sub">Your personal Deephaven server, fed live from QuestDB.</p>
<div class="status {state}"><span class="dot"></span><span>{label}</span></div>{main}
<div class="row">{"".join(ctl)}</div>{claude}<p class="meta">{meta}</p>{admin}"""
    return page(body, refresh=2 if state == "starting" else None)


def connect_page(mcp_url, grants, stale_days, new_token=None):
    """The Connect Claude page: the MCP URL, the user's grants, a form for personal tokens."""
    url = mcp_url + "/mcp"
    rows = "".join(
        f"<tr><td>{html.escape(g['client_name'])}<br><span class='meta'>{'token' if g['kind'] == 'pat' else 'app'} · "
        f"since {time.strftime('%Y-%m-%d', time.gmtime(g['created']))}"
        + (
            f" · used {time.strftime('%Y-%m-%d %H:%M', time.gmtime(g['last_used']))} UTC"
            if g.get("last_used")
            else ""
        )
        + (
            f" · expires {time.strftime('%Y-%m-%d', time.gmtime(g['expires']))}"
            if g.get("expires")
            else ""
        )
        + f"</span></td><td style='text-align:right'><form method='post' action='/connect/revoke'>"
        f"<input type='hidden' name='id' value='{html.escape(g['id'])}'><button class='ghost' style='padding:4px 10px;font-size:13px'>"
        f"Revoke</button></form></td></tr>"
        for g in grants
    )
    tok = ""
    if new_token:
        tok = (
            f"<div class='status'><span>Your new token (shown once):<br><code style='word-break:break-all'>"
            f"{html.escape(new_token)}</code></span></div>"
        )
    body = f"""<h1>Connect Claude</h1><p class="sub">Use Claude Desktop, claude.ai or Claude Code with your Deephaven
server: the same tools as the portal chat, acting as you.</p>
<label>MCP server URL</label><input readonly value="{html.escape(url)}" onclick="this.select()">
<p class="meta"><b>Claude (claude.ai, Desktop, mobile):</b> add a custom connector with this URL, then sign in
when asked. The hosted Claude apps connect from Anthropic's cloud, so this URL must be reachable from the
internet over HTTPS.<br><b>Claude Code:</b> <code>claude mcp add --transport http deephaven {html.escape(url)}</code>,
then <code>/mcp</code> to sign in (works on your own network).<br><b>Other MCP clients</b> that take a fixed
header: create a token below and send <code>Authorization: Bearer &lt;token&gt;</code>.</p>{tok}
<form method="post" action="/connect/token" class="row"><input name="label" placeholder="token name (e.g. laptop)"
style="flex:1;min-width:160px"><input name="days" type="number" min="1" max="365" value="30" style="width:90px">
<button class="ghost">Create token</button></form>
<p class="meta"><b>Connected apps and tokens</b></p><table>{rows or "<tr><td class='meta'>none yet</td></tr>"}</table>
<p class="meta">Access follows your QuestDB groups as of your last sign-in to this portal; after
{stale_days:g} days without one, connected apps must wait until you sign in again.</p>
<div class="row"><a class="btn ghost" href="/">Back</a><a class="btn ghost" href="/chat">Chat in the portal</a></div>"""
    return page(body)


def authorize_page(client, user, groups, host, local, params, consent):
    """OAuth consent: `host` is where the access goes, `local` that it is a loopback address,
    `params` the authorize request (only the OAuth fields are echoed as hidden inputs)."""
    warn = (
        (
            "<p class='err'>This app runs on your own computer (it receives the sign-in at a local address). "
            "Only continue if you started it yourself, just now.</p>"
        )
        if local
        else ""
    )
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{html.escape(v)}">'
        for k, v in params.items()
        if k
        in (
            "client_id",
            "redirect_uri",
            "state",
            "code_challenge",
            "code_challenge_method",
            "response_type",
            "scope",
            "resource",
        )
    )
    body = f"""<h1>Connect {html.escape(client["client_name"])}?</h1>
<p class="sub">It asks to work with your Deephaven server as <b>{html.escape(user)}</b>.</p>
<div class="status"><span>It will be able to read and change your notebooks, run code in your server, start and
stop it, and query QuestDB with your access ({html.escape(", ".join(groups))}).</span></div>
<p class="meta">Access is sent to <b>{html.escape(host)}</b>{" (" + html.escape(client["client_id"]) + ")" if client.get("cimd") else ""}.
You can revoke it at any time on the <a href="/connect">Connect Claude</a> page.</p>{warn}
<form method="post" action="/oauth/authorize" class="row">{hidden}<input type="hidden" name="consent" value="{consent}">
<button name="decision" value="allow">Allow</button><button class="ghost" name="decision" value="deny">Deny</button></form>"""
    return page(body)
