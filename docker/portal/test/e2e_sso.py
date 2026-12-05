"""Browser end-to-end test of single sign-on (Playwright + Chromium).

Needs the tenants stack with the bundled Keycloak and these users (password = name + "pw"):
  ops (admin), alice (quant), bob (research), eve (marketing), mallory (no qdb-* group; create
  it in the Keycloak console). Usage: python3 docker/portal/test/e2e_sso.py <screenshot dir>
CHROME_BIN selects the browser. Asserts: bob's server is 403 for alice, an admin can open alice's,
mallory gets "No access", sign-out ends the session. The rest is printed for review. Screenshots
and alice's session cookies (alice-cookies.json: a live login, delete it) go to the directory.
"""

import json
import os
import re
import sys

from playwright.sync_api import sync_playwright

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)


def red(u):
    return re.sub(r"(psk|code|state|session_state)=[^&]*", r"\1=…", u)


def status(ctx, url):
    pg = ctx.new_page()
    r = pg.goto(url)
    out = (r.status if r else None, red(pg.url)[:70], pg.inner_text("body")[:40].replace("\n", " "))
    pg.close()
    return out


def login(b, user, shots=False):
    ctx = b.new_context(viewport={"width": 1300, "height": 800})
    pg = ctx.new_page()
    pg.goto("http://dh.localhost:8000/")
    print(f"[{user}] redirected to: {red(pg.url)[:90]}")
    if shots:
        pg.screenshot(path=f"{OUT}/kc-login.png")
    pg.fill("#username", user)
    pg.fill("#password", user + "pw")
    pg.click("#kc-login")
    pg.wait_for_load_state()
    return ctx, pg


with sync_playwright() as p:
    b = p.chromium.launch(executable_path=os.environ.get("CHROME_BIN"))
    # bob first, so his server exists
    bctx, bpg = login(b, "bob")
    bpg.wait_for_selector("text=Open Deephaven", timeout=90000)
    print("[bob] portal:", bpg.inner_text("h1"), "|", bpg.inner_text(".meta").split("\n")[0][:80])
    # alice: full flow
    actx, apg = login(b, "alice", shots=True)
    apg.wait_for_selector("text=Open Deephaven", timeout=90000)
    apg.screenshot(path=f"{OUT}/portal-alice.png")
    print("[alice] portal:", apg.inner_text("h1"), "|", apg.inner_text(".meta").split("\n")[0][:80])
    with apg.expect_popup() as pop:
        apg.click("text=Open Deephaven")
    dh = pop.value
    dh.wait_for_selector(".monaco-editor textarea", state="attached", timeout=90000)
    print("[alice] own server:", red(dh.url), "-> Deephaven console loaded")
    dh.screenshot(path=f"{OUT}/dh-alice.png")
    denied = status(actx, "http://bob.dh.localhost:8000/ide/")
    assert denied[0] == 403, denied
    print("[alice] bob's server:", denied)
    json.dump(actx.cookies(), open(f"{OUT}/alice-cookies.json", "w"))
    # admin can open anyone's
    octx, opg = login(b, "ops")
    opg.wait_for_selector("text=All servers", timeout=90000)
    print("[ops] admin table:", " / ".join(opg.inner_text("table").split("\n")[:3]))
    allowed = status(octx, "http://alice.dh.localhost:8000/ide/")
    assert allowed[0] == 200, allowed
    print("[ops] alice's server:", allowed[:2])
    # eve: qdb-marketing (no grants in acl.conf), mallory: no qdb-* group at all
    ectx, epg = login(b, "eve")
    epg.wait_for_selector("text=Hi eve", timeout=30000)
    print("[eve] portal:", epg.inner_text("h1"))
    mctx, mpg = login(b, "mallory")
    assert mpg.inner_text("h1") == "No access", mpg.inner_text("body")
    print("[mallory]", mpg.inner_text("h1"), "|", mpg.inner_text(".err")[:90])
    mpg.screenshot(path=f"{OUT}/no-access.png")
    # sign-out ends the SSO session: the portal asks for a login again
    apg.click("text=Sign out")
    apg.wait_for_load_state()
    if apg.query_selector("#kc-logout"):  # Keycloak: "Do you want to log out?"
        apg.click("#kc-logout")
        apg.wait_for_load_state()
    apg.goto("http://dh.localhost:8000/")
    assert apg.query_selector("#username") is not None, apg.url
    print("[alice] after sign-out, portal ->", red(apg.url)[:70])
    print(
        "[alice] after sign-out, own server ->",
        status(actx, "http://alice.dh.localhost:8000/ide/")[1],
    )
    b.close()
