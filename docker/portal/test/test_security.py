"""Security fixes: CSRF guard, request size limits, per-app QuestDB scope, PidsLimit, registration rate."""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import apps
import auth
import containers
import grants
import handler
import httputil
import oauth

ORIGIN = "https://dh.example.com"


def hdrs(**kw):
    return {k.replace("_", "-"): v for k, v in kw.items()}


class Headers(dict):
    def get(self, k, d=None):
        for key, v in self.items():
            if key.lower() == k.lower():
                return v
        return d


def make_handler(headers):
    h = handler.Handler.__new__(handler.Handler)
    h.headers = Headers(headers)
    h.app = SimpleNamespace(cfg=SimpleNamespace(public_url=ORIGIN))
    return h


class CsrfTest(unittest.TestCase):
    def ok(self, **h):
        return make_handler(h)._same_origin()

    def test_same_origin_fetch_metadata(self):
        self.assertTrue(self.ok(**{"Sec-Fetch-Site": "same-origin"}))

    def test_cross_origin_refused(self):
        for site in ("same-site", "cross-site", "none"):  # same-site = an app-x.<domain> page
            self.assertFalse(self.ok(**{"Sec-Fetch-Site": site}), site)

    def test_fetch_metadata_wins_over_a_forged_origin(self):
        self.assertFalse(self.ok(**{"Sec-Fetch-Site": "same-site", "Origin": ORIGIN}))

    def test_origin_header(self):
        self.assertTrue(self.ok(Origin=ORIGIN))
        self.assertFalse(self.ok(Origin="https://app-x.dh.example.com"))
        self.assertFalse(self.ok(Origin="null"))

    def test_referer_fallback(self):
        self.assertTrue(self.ok(Referer=ORIGIN + "/apps/x"))
        self.assertFalse(self.ok(Referer="https://app-x.dh.example.com/"))
        self.assertFalse(self.ok(Referer=ORIGIN + ".evil.com/"))

    def test_nothing_sent_is_refused(self):
        self.assertFalse(self.ok())

    def test_post_dispatch_replies_403(self):
        h = make_handler({"Origin": "https://evil.example"})
        h.path = "/apps/x/delete"
        sent = []
        h.reply = lambda code, body, *a, **k: sent.append(code)
        h._offboard = lambda: sent.append("offboard")
        h._post()
        self.assertEqual(sent, [403])


class BodyLimitTest(unittest.TestCase):
    def test_bounds(self):
        self.assertEqual(httputil.content_length(Headers({}), 10), 0)
        self.assertEqual(httputil.content_length(Headers({"Content-Length": "10"}), 10), 10)
        for bad in ("-1", "-99999999", "11", "abc", "9" * 30):
            with self.assertRaises(httputil.BodyError, msg=bad):
                httputil.content_length(Headers({"Content-Length": bad}), 10)

    def test_form_and_json_use_it(self):
        h = make_handler({"Content-Length": "-5"})
        h.rfile = io.BytesIO(b"user=a")
        with self.assertRaises(httputil.BodyError):
            h._form()
        with self.assertRaises(httputil.BodyError):
            h.read_json()
        h = make_handler({"Content-Length": "6"})
        h.rfile = io.BytesIO(b"user=a")
        self.assertEqual(h._form(), {"user": "a"})

    def test_do_post_maps_it_to_413(self):
        h = make_handler({})
        sent = []
        h.reply = lambda code, *a, **k: sent.append(code)

        def boom():
            raise httputil.BodyError("request too large")

        h._post = boom
        h.do_POST()
        self.assertEqual(sent, [413])

    def test_timeouts_set(self):
        import mcp_http

        self.assertTrue(0 < handler.Handler.timeout <= 300)
        self.assertTrue(0 < mcp_http.McpHandler.timeout <= 300)

    def test_mcp_read_rejects_negative(self):
        import mcp_http

        m = mcp_http.McpHandler.__new__(mcp_http.McpHandler)
        m.headers = Headers({"Content-Length": "-1"})
        m.rfile = io.BytesIO(b"x" * 100)
        with self.assertRaises(httputil.BodyError):
            m._read()


ACL = """
group:admin admin
group:quant select *
group:research select trades
group:research select bbo(timestamp, symbol)
user:bob select orderbooks_1s
"""


class AppScopeTest(unittest.TestCase):
    def test_owner_perms(self):
        g = grants.parse(ACL)
        self.assertEqual(grants.owner_select(g, "x", ["quant"])[0], True)
        ev, al = grants.owner_select(g, "bob", ["research"])
        self.assertFalse(ev)
        self.assertEqual(
            al, {"trades": None, "bbo": {"timestamp", "symbol"}, "orderbooks_1s": None}
        )

    def test_lines_never_exceed_owner(self):
        ev, al = grants.owner_select(grants.parse(ACL), "bob", ["research"])
        self.assertEqual(
            grants.app_lines("demo", ["trades", "bbo"], ev, al),
            ["group:app-demo select bbo(symbol, timestamp)", "group:app-demo select trades"],
        )
        with self.assertRaises(ValueError):
            grants.app_lines("demo", ["perps_liquidity"], ev, al)
        with self.assertRaises(ValueError):
            grants.app_lines("demo", ["trades; drop"], True, {})

    def test_detect_from_source(self):
        ev, al = grants.owner_select(grants.parse(ACL), "bob", ["research"])
        src = "t = qdb.get_trades()\nq = 'select * from trades'\nperps_liquidity = 1"
        self.assertEqual(grants.detect_tables([src], ev, al), ["trades"])
        self.assertEqual(grants.detect_tables([src], True, {}), ["perps_liquidity", "trades"])
        self.assertEqual(grants.detect_tables(["nothing"], True, {}), [])

    def make_apps(self, tmp, owner_groups=("research",)):
        a = apps.Apps.__new__(apps.Apps)
        acl = os.path.join(tmp, "acl.conf")
        Path(acl).write_text(ACL)
        a.cfg = SimpleNamespace(acl_file=acl, apps_acl_file=os.path.join(tmp, "acl.apps.conf"))
        owner = SimpleNamespace(name="bob", groups=list(owner_groups))
        a.app = SimpleNamespace(users=SimpleNamespace(get=lambda n: owner if n == "bob" else None))
        a.db = {}
        a._status_cache = {}
        a.lock = threading.RLock()
        return a, owner

    def test_publish_scope_and_grants_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, owner = self.make_apps(tmp)
            self.assertEqual(a._scope_tables("demo", owner, ["trades"], []), ["trades"])
            self.assertEqual(a._scope_tables("demo", owner, None, ["x = trades"]), ["trades"])
            with self.assertRaises(apps.ToolError):
                a._scope_tables("demo", owner, ["perps_liquidity"], [])
            a.db["demo"] = {
                "name": "demo",
                "owner": "bob",
                "desired": "running",
                "current": 1,
                "versions": [{"n": 1, "tables": ["trades", "orderbooks_1s"]}],
            }
            a.write_grants()
            text = Path(a.cfg.apps_acl_file).read_text()
            self.assertIn("group:app-demo select trades", text)
            self.assertIn("group:app-demo select orderbooks_1s", text)
            self.assertNotIn("bbo", text)
            # the owner loses a group: the app loses the table on the next sweep
            owner.groups = []
            a.write_grants()
            self.assertEqual(
                grants.parse(Path(a.cfg.apps_acl_file).read_text()).get("group:app-demo"),
                [("select", "orderbooks_1s")],
            )

    def test_token_is_the_apps_not_the_owners(self):
        a, _ = self.make_apps(tempfile.gettempdir())
        ident = a.app_identity("demo")
        calls = []

        class D:
            def put_file(self, c, path, data):
                calls.append((c, path, data))

        a.app.docker = D()
        a.cfg.jwt_secret, a.cfg.token_ttl = b"s" * 32, 3600
        a._push_token({"name": "demo"})
        token = calls[0][2].strip()
        claims = auth.verify_jwt(b"s" * 32, token)
        self.assertEqual(claims["sub"], "app-demo")
        self.assertEqual(claims["groups"], ["app-demo"])
        self.assertNotIn("bob", json.dumps(claims))
        self.assertEqual(ident.groups, ["app-demo"])
        # users cannot be named app-*: no one can claim this identity

    def test_legacy_versions_get_detected_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, _ = self.make_apps(tmp)
            a.lock = threading.RLock()
            a.dir = tmp
            a.path = os.path.join(tmp, "apps.json")
            for nm, src in (("old", "t = qdb.get_trades()  # trades"), ("blank", "x = 1")):
                vdir = os.path.join(tmp, nm, "v1")
                os.makedirs(os.path.join(vdir, "lib"))
                Path(vdir, "notebook.py").write_text(src)
                a.db[nm] = {
                    "name": nm,
                    "owner": "bob",
                    "desired": "running",
                    "current": 1,
                    "versions": [{"n": 1}],  # stored before `tables` existed
                }
            a.write_grants()
            self.assertEqual(a.db["old"]["versions"][0]["tables"], ["trades"])
            self.assertEqual(a.db["blank"]["versions"][0]["tables"], [])
            self.assertTrue(a.db["blank"]["versions"][0]["legacy_no_tables"])
            self.assertIn("group:app-old select trades", Path(a.cfg.apps_acl_file).read_text())
            self.assertEqual(
                json.loads(Path(a.path).read_text())["old"]["versions"][0]["tables"], ["trades"]
            )

    def test_generation_separates_a_republished_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, _ = self.make_apps(tmp)
            a.lock = threading.RLock()
            a.db["demo"] = {"name": "demo", "gen": 111}
            self.assertEqual(a.app_identity("demo").groups, ["app-demo.g111"])
            self.assertEqual(a.app_identity("demo").name, "app-demo")
            a.db["demo"]["gen"] = 222  # deleted and published again
            self.assertEqual(a.app_identity("demo").groups, ["app-demo.g222"])
            self.assertEqual(
                grants.app_lines("demo", ["trades"], True, {}, 222),
                ["group:app-demo.g222 select trades"],
            )

    def test_concurrent_sweep_and_publish_never_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, _ = self.make_apps(tmp)
            a.lock = threading.RLock()
            errors = []

            def mutate():
                try:
                    for i in range(150):
                        with a.lock:
                            a.db[f"a{i}"] = {
                                "name": f"a{i}",
                                "owner": "bob",
                                "desired": "running",
                                "current": 1,
                                "versions": [{"n": 1, "tables": ["trades"]}],
                            }
                        if i % 3 == 0:
                            with a.lock:
                                a.db.pop(f"a{i}", None)
                except Exception as e:
                    errors.append(e)

            def sweep():
                try:
                    for _ in range(60):
                        a.write_grants()
                except Exception as e:
                    errors.append(e)

            ts = [threading.Thread(target=mutate)] + [
                threading.Thread(target=sweep) for _ in range(3)
            ]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(
                [f for f in os.listdir(tmp) if f.startswith(".acl.apps.")], []
            )  # no temp file left behind

    def test_app_identity_views_what_its_owner_views(self):
        a = apps.Apps.__new__(apps.Apps)
        users = {
            "bob": SimpleNamespace(name="bob", groups=["research"], is_admin=False),
            "amy": SimpleNamespace(name="amy", groups=["quant"], is_admin=False),
        }
        a.app = SimpleNamespace(users=SimpleNamespace(get=users.get))
        a.db = {
            "mine": {"name": "mine", "owner": "bob", "viewers": []},
            "shared": {"name": "shared", "owner": "amy", "viewers": ["group:research"]},
            "private": {"name": "private", "owner": "amy", "viewers": []},
        }
        self.assertTrue(a.can_view("app-mine", "shared"))  # its owner bob sees `shared`
        self.assertFalse(a.can_view("app-mine", "private"))
        self.assertFalse(a.can_view("app-ghost", "shared"))
        self.assertTrue(a.can_view("app-mine", "mine"))


class PidsLimitTest(unittest.TestCase):
    def test_in_container_spec(self):
        import config

        cfg = config.Config.__new__(config.Config)
        self.assertEqual(int(os.environ.get("PORTAL_PIDS_LIMIT", "1024")), 1024)
        c = SimpleNamespace(
            image="i",
            shared_notebooks=None,
            config_dir="/repo/config",
            questdb_host="q",
            network="n",
            routing="subdomain",
            bind_ip="0.0.0.0",
            dh_opts="",
            pids_limit=777,
            domain="d",
            scheme="http",
            traefik_entrypoint="web",
            traefik_certresolver=None,
            server_middlewares="",
        )
        body, _ = containers.container_body(
            c, name="dh-a", user="a", mem=1 << 30, cpus=1, labels={}, binds=[], env=[]
        )
        self.assertEqual(body["HostConfig"]["PidsLimit"], 777)
        # the ingest configuration is mounted read-only in every user server and app container
        self.assertIn("/repo/config:/config:ro", body["HostConfig"]["Binds"])
        c.config_dir = None
        body, _ = containers.container_body(
            c, name="dh-a", user="a", mem=1 << 30, cpus=1, labels={}, binds=[], env=[]
        )
        self.assertFalse([b for b in body["HostConfig"]["Binds"] if b.endswith(":/config:ro")])
        self.assertNotIn("PORTAL_PIDS_LIMIT_ABSENT", os.environ)
        del cfg


class ForwardedForTest(unittest.TestCase):
    def source(self, secret, sent, xff="9.9.9.9, 7.7.7.7"):
        import mcp_http

        h = mcp_http.McpHandler.__new__(mcp_http.McpHandler)
        h.app = SimpleNamespace(cfg=SimpleNamespace(proxy_secret=secret))
        h.headers = Headers({"X-Forwarded-For": xff, "X-Qdb-Proxy-Secret": sent})
        h.client_address = ("10.0.0.5", 1)
        return h._source()

    def test_xff_only_with_the_proxy_secret(self):
        self.assertEqual(self.source("s" * 16, "s" * 16), "7.7.7.7")
        self.assertEqual(self.source("s" * 16, ""), "10.0.0.5")
        self.assertEqual(self.source("s" * 16, "wrong"), "10.0.0.5")
        self.assertEqual(self.source("", ""), "10.0.0.5")


class RegisterRateTest(unittest.TestCase):
    def test_per_source_limit_and_fast_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            o = oauth.OAuthServer(
                b"k" * 32, os.path.join(tmp, "o.json"), "https://m", "https://m/mcp", "https://p/a"
            )
            meta = {"redirect_uris": ["https://c.example/cb"]}
            for _ in range(oauth.REGISTER_PER_IP):
                o.register(meta, "1.2.3.4")
            with self.assertRaises(oauth.OAuthError) as cm:
                o.register(meta, "1.2.3.4")
            self.assertEqual(cm.exception.status, 429)
            o.register(meta, "5.6.7.8")  # another address is unaffected
            # unused registrations expire after UNUSED_CLIENT_TTL, not a day
            for c in o.db["clients"].values():
                c["created"] -= oauth.UNUSED_CLIENT_TTL + 5
            o._prune_clients()
            self.assertEqual(o.db["clients"], {})


if __name__ == "__main__":
    unittest.main()
