"""Print the oauth2-proxy session cookie of <user> (password = user + "pw"), for curl checks."""

import sys

from playwright.sync_api import sync_playwright

user = sys.argv[1]
with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context()
    pg = ctx.new_page()
    pg.goto("http://dh.localhost:8000/")
    pg.fill("#username", user)
    pg.fill("#password", user + "pw")
    pg.click("#kc-login")
    pg.wait_for_selector("text=Hi " + user)
    print(
        "; ".join(
            f"{c['name']}={c['value']}" for c in ctx.cookies() if c["name"].startswith("_qdb_sso")
        )
    )
    b.close()
