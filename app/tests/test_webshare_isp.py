"""Unit tests for Webshare ISP rotation + Instagram wiring in bb_client, media_gather, and profile_extract.
All network/Browserbase calls are faked at the wire boundary with synthetic data."""
import contextlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import bb_client  # noqa: E402
import db  # noqa: E402
import media_gather as mg  # noqa: E402
import profile_extract as pe  # noqa: E402
import upstream_stub as stub  # noqa: E402
import webshare_isp as ws  # noqa: E402


def _fake_ws_http(url, headers):
    tok = headers["Authorization"].split()[-1]
    if "/subscription/plan/" in url:
        if tok == "tok1":
            return {"results": [
                {"id": 101, "status": "active", "proxy_subtype": "isp"},
                {"id": 102, "status": "active", "proxy_subtype": "default"},
                {"id": 103, "status": "expired", "proxy_subtype": "isp"},
            ]}
        return {"results": [{"id": 201, "status": "active", "proxy_subtype": "isp"}]}
    if "plan_id=101" in url:
        return {"results": [
            {"valid": True, "proxy_address": "10.1.0.1", "port": 6001, "username": "u1", "password": "p1", "country_code": "DE"},
            {"valid": True, "proxy_address": "10.1.0.2", "port": 6002, "username": "u1", "password": "p1", "country_code": "DE"},
            {"valid": False, "proxy_address": "10.1.0.9", "port": 6009, "username": "u1", "password": "p1", "country_code": "DE"},
        ]}
    if "plan_id=201" in url:
        return {"results": [
            {"valid": True, "proxy_address": "10.2.0.1", "port": 7001, "username": "u2", "password": "p2", "country_code": "US"},
            {"valid": True, "proxy_address": "10.2.0.2", "port": 7002, "username": "u2", "password": "p2", "country_code": "FR"},
        ]}
    raise AssertionError(f"unexpected url: {url}")


class _Resp(io.BytesIO):
    def __init__(self, body, status=200, ctype="text/html; charset=utf-8"):
        super().__init__(body)
        self.status, self.headers = status, {"Content-Type": ctype}

    def getcode(self):
        return self.status


class TestWebsharePool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("WEBSHARE_"):
                os.environ.pop(k, None)
        os.environ["WEBSHARE_ISP_STATE_DIR"] = os.path.join(self.tmp.name, "ws")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.tmp.cleanup()

    def test_disabled_without_keys_or_pool(self):
        self.assertFalse(ws.enabled())
        self.assertEqual(ws.load_api_keys(), [])

    def test_fetch_filters_isp_interleaves_and_caches_0600(self):
        os.environ["WEBSHARE_API_KEY"] = "tok1"
        os.environ["WEBSHARE_API_KEY_2"] = "tok2"
        self.assertTrue(ws.enabled())
        pool = ws.load_pool(now=1000.0, http_get=_fake_ws_http)
        self.assertEqual(len(pool), 4)
        self.assertEqual([p["country"] for p in pool], ["DE", "US", "FR", "DE"])
        pool_path = os.path.join(os.environ["WEBSHARE_ISP_STATE_DIR"], "pool.json")
        self.assertEqual(stat.S_IMODE(os.stat(pool_path).st_mode), 0o600)
        # Cached within TTL: no network call needed
        again = ws.load_pool(now=1060.0, http_get=lambda u, h: (_ for _ in ()).throw(AssertionError("should use cache")))
        self.assertEqual([p["key"] for p in again], [p["key"] for p in pool])

    def test_rotation_cooldown_and_soonest_fallback(self):
        os.environ["WEBSHARE_API_KEY"] = "tok1"
        os.environ["WEBSHARE_API_KEY_2"] = "tok2"
        ws.load_pool(now=1000.0, http_get=_fake_ws_http)
        p1 = ws.next_proxy(now=1001.0)
        p2 = ws.next_proxy(now=1001.0)
        self.assertNotEqual(p1["key"], p2["key"])
        ws.mark_cooldown(p2["key"], "wall", duration_s=600, now=1002.0)
        picked = [ws.next_proxy(now=1010.0)["key"] for _ in range(6)]
        self.assertNotIn(p2["key"], picked)
        # Cool down every IP: picks soonest expiring
        for p in ws.load_pool(now=1010.0):
            dur = 120 if p["key"] == p1["key"] else 1800
            ws.mark_cooldown(p["key"], "wall", duration_s=dur, now=1010.0)
        self.assertEqual(ws.next_proxy(now=1020.0)["key"], p1["key"])

    def test_domain_pattern_excludes_image_cdns_and_safe_tag_masks(self):
        rx = re.compile(ws.IG_DOMAIN_PATTERN)
        for hit in ("instagram.com", "www.instagram.com", "i.instagram.com"):
            self.assertRegex(hit, rx)
        for miss in ("scontent-fra5-1.cdninstagram.com", "cdninstagram.com", "scontent.fbcdn.net", "evilinstagram.com"):
            self.assertNotRegex(miss, rx)
        sample = {"ip": "207.71.12.34", "port": 6789, "username": "secretuser", "password": "secretpass", "country": "US"}
        rules = ws.bb_proxy_rules(sample)
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[0]["type"], "external")
        self.assertEqual(rules[0]["domainPattern"], ws.IG_DOMAIN_PATTERN)
        self.assertEqual(rules[1], {"type": "none"})
        tag = ws.safe_tag(sample)
        self.assertEqual(tag, "207.71.x.x:6789 (US)")
        self.assertNotIn("secret", tag)
        self.assertNotIn("12.34", tag)

    def test_bb_client_create_accepts_external_proxy_list(self):
        bodies = []
        fake_call = lambda m, p, k, b, t=15: bodies.append(b) or {"id": "s1", "connectUrl": "wss://x"}
        rules = [{"type": "external", "server": "http://10.2.0.1:7001", "username": "u", "password": "p"}, {"type": "none"}]
        bb_client.create("k", "proj", 60, time.monotonic() + 60, proxies=rules, call=fake_call)
        bb_client.create("k", "proj", 60, time.monotonic() + 60, proxies=True, call=fake_call)
        bb_client.create("k", "proj", 60, time.monotonic() + 60, proxies=False, call=fake_call)
        self.assertEqual(bodies[0]["proxies"], rules)
        self.assertIs(bodies[1]["proxies"], True)
        self.assertNotIn("proxies", bodies[2])


class TestInstagramWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved_env = dict(os.environ)
        for k in list(os.environ):
            if k.startswith("WEBSHARE_"):
                os.environ.pop(k, None)
        os.environ["WEBSHARE_ISP_STATE_DIR"] = os.path.join(self.tmp.name, "ws")
        os.environ["WEBSHARE_API_KEY"] = "tok1"
        os.environ["WEBSHARE_API_KEY_2"] = "tok2"
        os.environ["BROWSERBASE_API_KEY"] = "fake"
        os.environ["BROWSERBASE_PROJECT_ID"] = "fake"
        os.environ["DATA_DIR"] = self.tmp.name
        ws.load_pool(now=time.time(), http_get=_fake_ws_http)

        self.saved_db = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp.name, "t.db")
        db.init_db()
        self.saved_ws_open = ws.http_open
        self.saved_mg = (mg._bb_create, mg._bb_release, mg._cdp_page, mg.urlopen, mg.BB_CREATE_GAP, mg.log)
        mg.BB_CREATE_GAP = 0

    def tearDown(self):
        ws.http_open = self.saved_ws_open
        (mg._bb_create, mg._bb_release, mg._cdp_page, mg.urlopen, mg.BB_CREATE_GAP, mg.log) = self.saved_mg
        db.DB_PATH = self.saved_db
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.tmp.cleanup()

    def test_ig_embed_direct_first_then_isp_fallback_and_cooldown(self):
        seen_proxies, direct_calls = [], []
        saved_def_open, saved_page_open = mg._DEFAULT_PAGE_OPEN, mg.page_open

        def fake_direct_ok(req, timeout=None):
            direct_calls.append(req.full_url)
            return _Resp(stub.embed_page())

        def fake_direct_wall(req, timeout=None):
            direct_calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "/accounts/login/"}, None)

        def fake_open(req, timeout, proxy):
            seen_proxies.append(proxy["key"])
            if len(seen_proxies) == 1:
                raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "/accounts/login/"}, None)
            return _Resp(stub.embed_page())

        try:
            # Tier 1: direct succeeds -> zero proxy calls
            mg._DEFAULT_PAGE_OPEN = mg.page_open = fake_direct_ok
            ws.http_open = fake_open
            self.assertEqual(len(mg.ig_embed_grid(stub.HANDLE)), 6)
            self.assertEqual(len(direct_calls), 1)
            self.assertEqual(seen_proxies, [])

            # Tier 2: direct gets 302 wall -> rotates Webshare ISP, cools down walled IP, succeeds on 2nd IP
            mg._DEFAULT_PAGE_OPEN = mg.page_open = fake_direct_wall
            urls = mg.ig_embed_grid(stub.HANDLE)
            self.assertEqual(len(urls), 6)
            self.assertEqual(len(seen_proxies), 2)
            self.assertNotEqual(seen_proxies[0], seen_proxies[1])
            self.assertNotEqual(ws.next_proxy()["key"], seen_proxies[0])
        finally:
            mg._DEFAULT_PAGE_OPEN, mg.page_open = saved_def_open, saved_page_open

    def test_profile_ig_html_direct_first_then_isp_fallback(self):
        seen_proxies, direct_calls = [], []
        ig_html = (
            f'<meta property="og:title" content="Mira Example (&#064;{stub.HANDLE}) &#x2022; Instagram">'
            f'<meta property="og:description" content="12.5K Followers, 10 Following - {stub.HANDLE}">'
            f'<meta property="og:image" content="https://scontent.cdninstagram.com/v/av.jpg">'
        ).encode()

        def fake_direct_ok(req, timeout=None):
            direct_calls.append(req.full_url)
            return _Resp(ig_html)

        def fake_direct_wall(req, timeout=None):
            direct_calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "/accounts/login/"}, None)

        def fake_open(req, timeout, proxy):
            seen_proxies.append(proxy["key"])
            if len(seen_proxies) == 1:
                raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "/accounts/login/"}, None)
            return _Resp(ig_html)

        saved_def_u, saved_u = pe._DEFAULT_URLOPEN, pe.urlopen
        try:
            # Tier 1: direct succeeds -> zero proxy calls
            pe._DEFAULT_URLOPEN = pe.urlopen = fake_direct_ok
            ws.http_open = fake_open
            got0 = pe._ig_html(pe.urlopen, stub.HANDLE)
            self.assertEqual(got0["full_name"], "Mira Example")
            self.assertEqual(seen_proxies, [])

            # Tier 2: direct gets 302 -> falls back to Webshare ISP, cools down walled IP, succeeds on 2nd
            pe._DEFAULT_URLOPEN = pe.urlopen = fake_direct_wall
            got = pe._ig_html(pe.urlopen, stub.HANDLE)
            self.assertIsNotNone(got)
            self.assertEqual(got["full_name"], "Mira Example")
            self.assertEqual(got["followers"], 12500)
            self.assertEqual(got["avatar_url"], "https://scontent.cdninstagram.com/v/av.jpg")
            self.assertEqual(len(seen_proxies), 2)
            self.assertNotEqual(ws.next_proxy()["key"], seen_proxies[0])
        finally:
            pe._DEFAULT_URLOPEN, pe.urlopen = saved_def_u, saved_u

    def test_browser_grid_uses_external_isp_and_retries_on_login_wall(self):
        grid_urls = [f"{stub.IG_CDN}g{i}.jpg" for i in range(4)]
        mg.urlopen = stub.FakeCDN({u: stub.synth(640, 640, 50 + i) for i, u in enumerate(grid_urls)})
        logs, created_proxies, released = [], [], []
        mg.log = logs.append

        def fake_create(key, proj, timeout, deadline, proxies=False):
            created_proxies.append(proxies)
            return {"id": f"s{len(created_proxies)}", "connectUrl": "wss://fake"}

        mg._bb_create = fake_create
        mg._bb_release = lambda k, p, sid: released.append(sid) or True

        class _WallThenGoodPage:
            def __init__(self, attempt):
                self.attempt = attempt
                self.url = "about:blank"

            def on(self, ev, fn):
                pass

            def goto(self, url, wait_until=None, timeout=None):
                self.url = "https://www.instagram.com/accounts/login/" if self.attempt == 1 else url

            def wait_for_selector(self, sel, timeout=None):
                if self.attempt == 1:
                    raise TimeoutError("login wall")
                return True

            def evaluate(self, js, arg=None):
                return {"og": None, "items": [{"src": u, "w": 640, "h": 640} for u in grid_urls]}

        attempt = [0]

        @contextlib.contextmanager
        def fake_cdp(url, deadline):
            attempt[0] += 1
            yield _WallThenGoodPage(attempt[0])

        mg._cdp_page = fake_cdp
        g = mg._Gallery("slugWSGRID1")
        st = mg.browser_split(g, handle=stub.HANDLE, ig=stub.HANDLE, profile=None, leak=(set(), set()),
                              deadline=time.monotonic() + 60, want_google=False, want_grid=True)
        self.assertEqual(st["instagram"], 4)
        self.assertTrue(st["ok"])
        self.assertEqual(len(created_proxies), 2)
        self.assertEqual(released, ["s1", "s2"])
        # Both sessions used external Webshare ISP rules (never paid BB proxies=True) with different IPs
        for p in created_proxies:
            self.assertIsInstance(p, list)
            self.assertEqual(p[0]["type"], "external")
            self.assertEqual(p[0]["domainPattern"], ws.IG_DOMAIN_PATTERN)
            self.assertEqual(p[1], {"type": "none"})
        self.assertNotEqual(created_proxies[0][0]["server"], created_proxies[1][0]["server"])
        joined_logs = "\n".join(logs)
        self.assertNotIn("p1", joined_logs)
        self.assertNotIn("p2", joined_logs)

    def test_browser_grid_private_account_does_not_retry_or_cooldown(self):
        created_proxies, released = [], []
        mg._bb_create = lambda k, p, t, d, proxies=False: created_proxies.append(proxies) or {"id": "s1", "connectUrl": "wss://fake"}
        mg._bb_release = lambda k, p, sid: released.append(sid) or True

        class _PrivatePage:
            url = f"https://www.instagram.com/{stub.HANDLE}/"
            def on(self, ev, fn): pass
            def goto(self, url, wait_until=None, timeout=None): self.url = url
            def wait_for_selector(self, sel, timeout=None): raise TimeoutError("private profile")

        mg._cdp_page = contextlib.contextmanager(lambda url, deadline: (yield _PrivatePage()))
        g = mg._Gallery("slugWSPRIV1")
        st = mg.browser_split(g, handle=stub.HANDLE, ig=stub.HANDLE, profile=None, leak=(set(), set()),
                              deadline=time.monotonic() + 60, want_google=False, want_grid=True)
        self.assertEqual(st["instagram"], 0)
        self.assertEqual(len(created_proxies), 1)
        self.assertEqual(released, ["s1"])
        cursor = json.load(open(os.path.join(os.environ["WEBSHARE_ISP_STATE_DIR"], "cursor.json")))
        self.assertEqual(cursor["cooldowns"], {})


if __name__ == "__main__":
    unittest.main()
