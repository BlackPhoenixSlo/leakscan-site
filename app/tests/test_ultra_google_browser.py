"""ultra/google_browser.py and its use in build_cse.py / live_stream_site.py. Browserbase, Google and playwright are faked at the seams
(_rest, _playwright, _open_link, cse_scanner._call); the pages are made up, shaped like the real ones."""
import asyncio
import importlib.util
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import types
import urllib.error

import pytest

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _ultra(*names):
    """ultra/'s own modules, leaving no trace: app/ has a netloc, cse_scanner and build_cse too, for other tests."""
    saved, mods, path = {n: sys.modules.pop(n, None) for n in names}, [], list(sys.path)
    sys.path.insert(0, str(ULTRA))
    try:
        for n in names:
            spec = importlib.util.spec_from_file_location(n, ULTRA / f"{n}.py")
            sys.modules[n] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sys.modules[n])
            mods.append(sys.modules[n])
        return mods
    finally:
        sys.path[:] = path
        for n, m in saved.items():
            sys.modules.pop(n, None)
            if m:
                sys.modules[n] = m


_, g, cse_scanner, build_cse = _ultra("netloc", "google_browser", "cse_scanner", "build_cse")

KEY, PROJECT, TOKEN = "bb-test-key", "bb-test-project", "wss-test-token"
THUMB = "data:image/jpeg;base64,/9j/%s=="
CAPTCHA = '<form id="captcha-form"></form>'
JS_WALL = "<noscript>enable javascript</noscript>"
EMPTY = '<div id="search"></div><p>Your search did not match any documents.</p>'


def images_page(n=45, at=0):
    return '<div id="rso">' + "".join(
        f'<div class="x" data-lpage="https://www.site{i}.example/janedoee/{i}" data-docid="d{i}"><img alt="janedoee {i}" src="{THUMB % f"AAAA{i:04d}"}"></div>'
        for i in range(at, at + n)) + "</div>"


def web_page(n=3, at=0):
    return '<div id="rso"><div id="result-stats">About 1,240 results</div>' + "".join(
        f'<div><a href="/goto?url=T{i}"><h3>janedoee &amp; {i}</h3><cite>https://www.web{i}.example › janedoee</cite></a>'
        f'<div class="VwiC3b">snippet {i}</div></div>' for i in range(at, at + n)) + "</div>"


class Cdp:
    def __init__(self, bb, sid):
        self.bb, self.sid, self.on_, self.sent = bb, sid, {}, []

    def on(self, name, fn):
        self.on_[name] = fn

    async def send(self, name, args=None):
        self.sent.append((name, args))
        self.bb.cdp_log.append((self.sid, name, args))

    def traffic(self, url, size):
        rid = f"r{len(self.sent)}-{time.monotonic_ns()}"
        self.on_["Network.requestWillBeSent"]({"requestId": rid, "request": {"url": url}})
        self.on_["Network.dataReceived"]({"requestId": rid, "encodedDataLength": size // 2})
        self.on_["Network.loadingFinished"]({"requestId": rid, "encodedDataLength": size})


class Page:
    def __init__(self, bb, sid, script):
        self.bb, self.sid, self.script, self.url, self.cdp = bb, sid, script, "about:blank", None

    async def goto(self, url, **kw):
        self.bb.loads.append((self.sid, url))
        kind = self.script if isinstance(self.script, str) else self.script(url)
        self.url = url
        if kind == "hang":
            await asyncio.sleep(60)
        if kind == "captcha":
            self.url = "https://www.google.com/sorry/index?continue=x"
        web = "tbm=isch" not in url
        at = 10 * len([1 for _, u in self.bb.loads if "tbm=isch" not in u]) if web else 0
        self.html = {"captcha": CAPTCHA, "js": JS_WALL, "none": EMPTY}.get(kind) or (web_page(at=at) if web else images_page())
        if kind == "flood":                     # a page that never stops; like Chrome: no encoded size until it is complete
            self.cdp.on_["Network.requestWillBeSent"]({"requestId": "flood", "request": {"url": url}})
            while not any(n == "Page.stopLoading" for n, _ in self.cdp.sent):
                self.bb.bytes[self.sid] += 100_000
                self.cdp.on_["Network.dataReceived"]({"requestId": "flood", "encodedDataLength": 0, "dataLength": 100_000})
                await asyncio.sleep(0.001)
        self.bb.bytes[self.sid] += self.bb.page_bytes
        self.cdp.traffic(url, self.bb.page_bytes)
        self.cdp.traffic("https://fonts.gstatic.com/x", 9_000_000)      # not proxied, not counted

    async def content(self):
        return self.html


class BB:
    """Browserbase and playwright. `scripts[n]` is what the n-th session meets: ok / captcha / js / none / hang / flood / refuse / noconnect."""

    def __init__(self, scripts, page_bytes=300_000, billed=None):
        self.scripts, self.page_bytes, self.billed = scripts, page_bytes, billed
        self.created, self.released, self.loads, self.cdp_log, self.bytes, self.polls = [], [], [], [], {}, 0
        self.lock = threading.Lock()

    def rest(self, method, path, body=None, timeout=10):
        if path == "/sessions":
            with self.lock:
                n = len(self.created)
                script = self.scripts[min(n, len(self.scripts) - 1)]
                self.created.append(body)
            if script == "refuse":
                raise urllib.error.HTTPError("https://x/?key=" + KEY, 402, "no", {}, None)
            self.bytes[str(n)] = 0
            return {"id": str(n), "connectUrl": f"wss://connect.example/?signingKey={TOKEN}&sid={n}"}
        sid = path.rsplit("/", 1)[1]
        if method == "GET":
            self.polls += 1
            if self.billed:
                return {"proxyBytes": self.billed(self, sid)}
            return {"proxyBytes": int(self.bytes[sid] * 1.04)}
        assert body["status"] == "REQUEST_RELEASE"
        self.released.append(sid)
        return {"status": "COMPLETED", "proxyBytes": 0}

    async def connect(self, url, timeout=0):
        sid = url.rsplit("=", 1)[1]
        script = self.scripts[min(int(sid), len(self.scripts) - 1)]
        if script == "noconnect":
            raise RuntimeError(f"cannot connect to {url}")
        page = Page(self, sid, script)
        page.cdp = Cdp(self, sid)

        async def same(x=None):
            return x

        ctx = types.SimpleNamespace(pages=[page], add_cookies=same, new_cdp_session=lambda p: same(page.cdp))
        return types.SimpleNamespace(contexts=[ctx], close=same)

    async def playwright(self):
        async def stop():
            pass
        return types.SimpleNamespace(chromium=types.SimpleNamespace(connect_over_cdp=self.connect), stop=stop)

    def proxied(self):
        return [b for b in self.created if b.get("proxies")]

    def all_released(self):
        return set(self.bytes) <= set(self.released)


@pytest.fixture
def run(monkeypatch, tmp_path):
    """run(scripts, route) -> (Google, BB, log text)"""
    monkeypatch.setenv("BROWSERBASE_API_KEY", KEY)
    monkeypatch.setenv("BROWSERBASE_PROJECT_ID", PROJECT)
    monkeypatch.setenv("GOOGLE_BB_WALL_SECONDS", "0")
    for k in ("GOOGLE_API_KEY", "GOOGLE_CSE_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(g, "_open_link", lambda link: (link.replace("/goto?url=T", "https://www.web.example/janedoee/"), None))
    g.init_ledger(str(tmp_path))

    def go(scripts, route="direct", names=("janedoee",), **kw):
        bb, log = BB(scripts, **kw), []
        monkeypatch.setattr(g, "_rest", bb.rest)
        monkeypatch.setattr(g, "_playwright", bb.playwright)
        G = g.Google(list(names), str(tmp_path), log.append)
        G.queries = {"images": ["janedoee nude leaks", "janedoee leaks"], "web": ["janedoee", "janedoee leaked", "janedoee nude"]}
        G.run(route)
        text = "\n".join(log)
        for secret in (KEY, PROJECT, TOKEN, "wss:"):
            assert secret not in text
        assert bb.all_released(), (bb.bytes, bb.released)
        assert not G.open
        return G, bb, text
    return go


def spent(tmp_path):
    return [c["spent"] + sum(c["open"].values()) for c in json.loads((tmp_path / g.LEDGER).read_text())["clients"]]


# ── one scan, no proxy ───────────────────────────────────────────────────────
def test_results_come_in_cse_scanners_shapes_without_a_proxy(run):
    G, bb, log = run(["ok"])
    web = cse_scanner._parse_items({"items": [{"link": "https://a.example/x"}]})[0]
    img = cse_scanner._parse_image_items({"items": [{"link": "https://a.example/x", "image": {"thumbnailLink": "t"}}]})[0]
    assert len(G.images) == 45 and {frozenset(r) for r in G.images} == {frozenset(img)}
    assert len(G.web) == 9 and {frozenset(r) for r in G.web} == {frozenset(web)}
    assert G.images[0] == {"image": THUMB % "AAAA0000", "full": "", "host": "site0.example", "title": "janedoee 0"}
    assert (G.web[0]["title"][:10], G.web[0]["host"], G.total) == ("janedoee &", "web.example", "1240")
    assert not bb.proxied() and G.proxy_bytes == 0
    assert all(b["timeout"] <= 90 for b in bb.created)


@pytest.mark.parametrize("wall,word", [("captcha", "captcha wall"), ("js", "js wall")])
def test_a_wall_is_a_wall_and_not_zero_results(run, wall, word):
    G, bb, log = run([wall])
    assert not G.images and not G.web and len(bb.created) == 4
    assert word in log and "no results" not in log


def test_google_saying_no_results_is_not_a_wall(run):
    G, bb, log = run(["none"])
    assert "no results" in log and "wall" not in log


@pytest.mark.parametrize("bad", ["captcha", "js", "refuse", "noconnect"])
def test_one_good_session_of_three_is_enough(run, bad):
    G, bb, log = run([bad, bad, "ok"])
    assert len(G.images) == 45 and G.web


def test_hanging_pages_end_at_the_time_limit(run, monkeypatch):
    monkeypatch.setenv("GOOGLE_BB_SECONDS", "1")
    t0 = time.monotonic()
    G, bb, log = run(["hang"])
    assert time.monotonic() - t0 < 4 and "stopped: 1 s" in log and len(bb.created) == 3


def test_page_and_daily_caps(run, monkeypatch, tmp_path):
    monkeypatch.setenv("GOOGLE_BB_PAGES", "2")
    G, bb, log = run(["ok"])
    assert len(bb.loads) == 2 and "pages per scan" in log
    monkeypatch.setenv("GOOGLE_BB_DAILY", "3")
    G, bb, log = run(["ok"])
    assert len(bb.loads) == 1 and "page loads per day" in log
    (tmp_path / g.LOADS).write_text("broken")
    assert not run(["ok"])[1].loads


def test_a_session_created_after_the_end_goes_right_back(run, monkeypatch):
    monkeypatch.setenv("GOOGLE_BB_SECONDS", "1")
    rest = BB.rest

    def slow(self, method, path, *a, **kw):
        if path == "/sessions":
            time.sleep(1.5)
        return rest(self, method, path, *a, **kw)
    monkeypatch.setattr(BB, "rest", slow)
    G, bb, log = run(["ok"])
    assert bb.created and not bb.loads      # run() itself asserts they were all released


def test_sigterm_releases_every_session_and_keeps_the_reservation(tmp_path):
    g.init_ledger(str(tmp_path))
    code = f"""
import sys; sys.path[:0] = [{str(ULTRA)!r}, {str(pathlib.Path(__file__).parent)!r}]
import test_ultra_google_browser as t
bb = t.BB(["hang"]); t.g._rest = bb.rest; t.g._playwright = bb.playwright
rest = bb.rest
def loud(m, p, b=None, timeout=10):
    d = rest(m, p, b, timeout)
    if b and b.get("status"): print("released", p, flush=True)
    return d
t.g._rest = loud
goto = t.Page.goto
async def say(self, url, **kw):
    print("loading", flush=True); await goto(self, url, **kw)
t.Page.goto = say
G = t.g.Google(["janedoee"], {str(tmp_path)!r}); G.queries = {{"images": ["a", "b"], "web": ["c", "d"]}}
G.run("proxy")
"""
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                         env={**os.environ, "BROWSERBASE_API_KEY": KEY, "BROWSERBASE_PROJECT_ID": PROJECT})
    try:
        assert p.stdout.readline() == "loading\n"
        t0 = time.monotonic()
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=10)
    finally:
        p.kill()
    assert p.returncode == 143 and "released /sessions/0" in out and time.monotonic() - t0 < 2
    assert spent(tmp_path) == [g.RESERVE]


# ── Google's /goto links ─────────────────────────────────────────────────────
def test_links_open_at_googles_pace_and_fall_back_to_the_site(monkeypatch):
    calls, ready = [], {}

    def link(href):
        now = time.monotonic()
        calls.append(href)
        if href == "/goto?url=T2":
            return "", 60
        if now < ready.setdefault(href, now + (0.2 if href == "/goto?url=T1" else 0)):
            return "", ready[href] - now
        return href.replace("/goto?url=T", "https://web.example/janedoee/"), None
    monkeypatch.setattr(g, "_open_link", link)
    rows, closed = g.open_links([g.parse_web(web_page(4))], 2)
    assert [r["link"] for r in rows] == ["https://web.example/janedoee/0", "https://web.example/janedoee/1",
                                         "https://www.web2.example", "https://web.example/janedoee/3"]
    assert closed == 1 and rows[2]["host"] == "web2.example" and "site" not in rows[0]
    assert calls.count("/goto?url=T1") == 2 and calls.count("/goto?url=T2") == 1


@pytest.mark.parametrize("target", ["http://127.0.0.1:8090/janedoee", "http://localhost/janedoee", "http://10.0.0.5/janedoee", "http://[::1]/janedoee",
                                    "http://2130706433/janedoee", "http://printer.local/janedoee", "https://[bad/janedoee", "javascript:alert(1)",
                                    "https://www.google.com/sorry/index?continue=x", "https://consent.google.com/ml"])
def test_a_link_to_a_private_host_or_googles_own_wall_becomes_the_site(monkeypatch, target):
    monkeypatch.setattr(g, "_open_link", lambda link: (target, None))
    rows, closed = g.open_links([g.parse_web(web_page(1))], 1)
    assert [r["link"] for r in rows] == ["https://www.web0.example"] and closed == 1


def test_an_address_with_markup_gives_no_host():
    bad = "https://a.example&quot;&gt;&lt;img src=x&gt;/janedoee"
    assert g.parse_images(f'<div data-lpage="{bad}"></div><img src="{THUMB % "AAAA"}">')[0]["host"] == ""
    assert g.open_links([g.parse_web(f'<a href="{bad}"><h3>t</h3></a>')], 1)[0] == []


def test_a_snippet_saying_no_results_does_not_lose_the_page():
    assert g.classify("https://www.google.com/search", web_page(2).replace("snippet 1", "No results found for janedoee")) == "results"
    assert g.classify("https://www.google.com/search", "<p>No results found for janedoee</p>" + web_page(2)) == "none"


# ── the proxy budget ─────────────────────────────────────────────────────────
def test_proxied_session_is_charged_browserbases_own_count(run, tmp_path):
    G, bb, log = run(["ok"], "proxy")
    assert G.images and G.web and len(bb.created) == len(bb.proxied()) == 1
    assert bb.created[0]["proxies"] == [{"type": "browserbase", "domainPattern": r"(^|\.)google\.com$"}]
    assert spent(tmp_path) == [G.proxy_bytes] == [int(600_000 * 1.04)]


def test_cap_hit_in_the_middle_of_a_page_cuts_the_download(run, tmp_path):
    G, bb, log = run(["flood"], "proxy")
    assert "stopped: proxy bytes" in log and len(bb.created) == 1
    assert [n for _, n, _ in bb.cdp_log][-2:] == ["Page.stopLoading", "Page.close"]
    assert bb.bytes["0"] * 1.04 <= g.RESERVE and spent(tmp_path) == [int(bb.bytes["0"] * 1.04)]


@pytest.mark.parametrize("billed", [lambda bb, sid: 0, lambda bb, sid: 1000, lambda bb, sid: 1 / 0])
def test_an_unknown_bill_costs_the_whole_reservation(run, tmp_path, monkeypatch, billed):
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    G, bb, log = run(["ok"], "proxy", billed=billed)
    assert spent(tmp_path) == [g.RESERVE] and "bill unknown" in log


def test_the_bill_is_read_again_until_it_is_final(run, tmp_path, monkeypatch):
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    G, bb, log = run(["ok"], "proxy", billed=lambda bb, sid: 700_000 if bb.polls > 3 else 0)
    assert spent(tmp_path) == [700_000] and bb.polls == 4


def test_rescans_and_aliases_share_one_budget_and_never_pass_it(run, tmp_path):
    total = 0
    for i in range(20):
        names = [["Jane_Doee"], ["janedoee", "jdoee"], ["JDoee"]][i % 3]
        G, bb, log = run(["flood"], "proxy", names=names)
        total += sum(int(b * 1.04) for b in bb.bytes.values())
        if not bb.created:
            break
    assert "no proxy budget left" in log and i > 1
    assert total <= g.LIMIT and spent(tmp_path) == [total]
    assert run(["ok"], "proxy", names=["someoneelse"])[1].created       # another client has a budget of its own


def test_two_scans_at_once_cannot_reserve_more_than_the_limit(tmp_path):
    g.init_ledger(str(tmp_path))
    got = []
    ts = [threading.Thread(target=lambda: got.append(g.Ledger(str(tmp_path)).reserve(["janedoee"]))) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 12 and len([x for x in got if x]) == 1
    assert spent(tmp_path) == [g.RESERVE]


def test_the_size_of_a_page_counts_while_it_loads_and_is_corrected_when_complete():
    s = g._Session("0", "rid", 2_000_000)
    s._request({"requestId": "1", "request": {"url": "https://www.google.com/search"}})
    s._data({"requestId": "1", "encodedDataLength": 0, "dataLength": 1_650_000})
    assert (s.live, s.got, s.over.is_set()) == (1_652_000, 0, False)
    s._finished({"requestId": "1", "encodedDataLength": 580_000})
    assert (s.live, s.got) == (582_000, 580_000)
    s._request({"requestId": "2", "request": {"url": "https://www.google.com/search"}})
    s._data({"requestId": "2", "encodedDataLength": 0, "dataLength": 1_500_000})
    assert s.over.is_set()


def test_a_low_count_makes_later_sessions_stop_earlier(tmp_path):
    g.init_ledger(str(tmp_path))
    led = g.Ledger(str(tmp_path))
    rid, stop = led.reserve(["janedoee"])
    led.settle(rid, 500_000, 800_000)
    assert led.reserve(["janedoee"])[1] == stop - 300_000


@pytest.mark.parametrize("content", [None, "", "{}", "[]", '{"gap": 0, "clients": [{"ids": ["x"]}]}',
                                     '{"gap": -9000000, "clients": []}',
                                     '{"gap": 0, "clients": [{"ids": ["x"], "spent": NaN, "open": {}}]}'])
def test_no_usable_ledger_means_no_proxy(run, tmp_path, content):
    (tmp_path / g.LEDGER).unlink()
    if content is not None:
        (tmp_path / g.LEDGER).write_text(content)
    G, bb, log = run(["ok"], "proxy")
    assert not bb.created and "no proxy budget left" in log


def test_init_never_replaces_a_ledger(tmp_path):
    g.init_ledger(str(tmp_path))
    with pytest.raises(SystemExit):
        g.init_ledger(str(tmp_path))


def test_a_shared_alias_does_not_hand_over_another_models_results(tmp_path):
    def G(*names):
        return g.Google(names, str(tmp_path))
    G("jane", "janedoee").save([{"image": "a"}], [{"link": "l"}], 1)
    assert not G("janesmithh", "jane").load_saved()
    assert G("janedoee", "jane").load_saved()["images"] and G("jane").load_saved()["images"]


# ── build_cse.py ─────────────────────────────────────────────────────────────
def api_item(i):
    return {"link": f"https://api{i}.example/janedoee", "title": "t", "image": {"thumbnailLink": THUMB % f"BBBB{i}", "contextLink": f"https://api{i}.example/x"}}


@pytest.fixture
def scan(run, monkeypatch, tmp_path):
    """scan(scripts, api) -> (cse.json, BB, number of CSE calls, log). `api(query, search_type)` -> items; None: no CSE keys."""
    def go(scripts, api=None, keys=True):
        calls, bb = [], BB(scripts)
        monkeypatch.setattr(g, "_rest", bb.rest)
        monkeypatch.setattr(g, "_playwright", bb.playwright)
        monkeypatch.setattr(build_cse, "load_env", lambda: None)
        if api:
            monkeypatch.setenv("GOOGLE_API_KEY", "k")
            monkeypatch.setenv("GOOGLE_CSE_ID", "c")

            class Answer:
                def __init__(self, url, timeout=0):
                    q = g.parse_qs(g.urlsplit(url).query)
                    calls.append((q.get("searchType", ["web"])[0], q["q"][0]))
                    self.items = api(len(calls), *calls[-1])

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def read(self):
                    return json.dumps({"items": self.items}).encode()
            monkeypatch.setattr(build_cse.cse_scanner.urllib.request, "urlopen", Answer)
        if not keys:
            monkeypatch.delenv("BROWSERBASE_API_KEY", raising=False)
        out = tmp_path / "webscan_x.cse.json"
        monkeypatch.setattr(sys, "argv", ["build_cse.py", "--name", "janedoee", "--strong", "janedoee", "--client-names", "janedoee,jdoee", "--out", str(out)])
        build_cse.main()
        assert bb.all_released()
        return json.loads(out.read_text()), bb, calls
    return go


def test_scan_uses_google_and_no_paid_call_when_it_answers(scan, capsys):
    d, bb, calls = scan(["ok"], api=lambda n, kind, q: [api_item(n)])
    assert len(d["images"]) == 40 and d["n_sites"] and d["top_leaks"] and d["google_total"] == "1240"
    assert not calls and not bb.proxied() and d["cse_calls"] == 0
    err = capsys.readouterr().err
    assert "cost: 0.00 MB proxy ($0.0000) + 0 CSE calls ($0.000)" in err
    assert not any(x in err for x in (KEY, PROJECT, TOKEN, "wss:"))


def test_blocked_google_falls_back_to_the_api_not_to_the_proxy(scan):
    d, bb, calls = scan(["captcha"], api=lambda n, kind, q: [api_item(n)])
    assert d["images"] and d["top_leaks"] and calls and not bb.proxied()


@pytest.mark.parametrize("api", [lambda n, kind, q: [], lambda n, kind, q: 1 / 0])
def test_two_empty_or_failed_api_calls_end_the_api_then_the_proxy_runs(scan, api):
    d, bb, calls = scan(["captcha"] * 4 + ["ok"], api=api)
    assert len(calls) == 2 and len(bb.proxied()) == 1 and len(d["images"]) == 40 and d["top_leaks"]


def test_everything_blocked_still_finishes_and_keeps_the_saved_results(scan, tmp_path):
    d, bb, calls = scan(["captcha"])
    assert d["images"] == d["sites"] == [] and bb.proxied()
    good, _, _ = scan(["ok"])
    for c in json.loads((tmp_path / g.LEDGER).read_text())["clients"]:
        assert c["spent"]
    again, bb, _ = scan(["captcha"])
    assert (again["images"], again["sites"], again["top_leaks"]) == (good["images"], good["sites"], good["top_leaks"])
    g.forget(str(tmp_path), ["JDoee", "janedoee"])
    assert scan(["captcha"])[0]["images"] == []


def test_without_browserbase_keys_nothing_changes(scan, tmp_path):
    d, bb, calls = scan(["ok"], api=lambda n, kind, q: [api_item(n)], keys=False)
    assert not bb.created and [k for k, _ in calls[:3]] == ["image", "image", "web"] and len(calls) == 2 + 15 + 6
    empty, _, calls = scan(["ok"], api=lambda n, kind, q: [], keys=False)
    assert len(calls) == 2 + 7 + 3          # a full dry cycle of each seed list, as before: no early give-up
    assert sorted(p.name for p in tmp_path.iterdir()) == [g.LEDGER, "webscan_x.cse.json", "webscan_x.cse.raw.json"]


def test_inline_thumbnails_are_taken_as_they_are_and_checked():
    ok = THUMB % "AAAA"
    assert build_cse._fetch_thumb(ok) == ok
    for bad in ('data:image/jpeg;base64,AA"onerror=x', "data:image/svg+xml;base64,AAAA", "data:text/html;base64,AAAA", THUMB % ("A" * 600_000)):
        assert build_cse._fetch_thumb(bad) is None


# ── the scan does not wait for Google ────────────────────────────────────────
@pytest.mark.parametrize("keys", [True, False])
def test_deep_crawl_waits_for_google_only_without_browserbase(monkeypatch, tmp_path, keys):
    monkeypatch.syspath_prepend(str(ULTRA))
    import live_stream_site as L
    for k in ("BROWSERBASE_API_KEY", "BROWSERBASE_PROJECT_ID"):
        monkeypatch.setenv(k, "x") if keys else monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    monkeypatch.setattr(L, "_find_mega", lambda *a: None)
    order, deep = [], threading.Event()

    def pipeline(self, argv, line_cb=None):
        step = argv[argv.index("--only") + 1]
        if step == "cse":
            deep.wait(1.0)
        order.append(step)
        if step.startswith("seed"):
            deep.set()
        return 0
    monkeypatch.setattr(L.ScanJob, "_run_pipeline", pipeline)
    job = L.ScanJob()
    job.start("janedoee", [], "webscans/webscan_gbtest", no_variations=True)
    assert job.wait_stopped(10) and job.rc == 0
    assert order == (["scan", job.PHASE2, "cse", "gshots"] if keys else ["scan", "cse", job.PHASE2])
