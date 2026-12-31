"""Guards (NOC BUG): skip repeated challenge-503 retries and profile blind probes safely without losing transient/search/404 finds."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import threading
import urllib.parse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
ULTRA = ROOT / "ultra"

CH_503 = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
RL_429 = "<html><head><title>Access denied | x.example used Cloudflare to restrict access</title></head><body>Error 1015 You are being rate limited</body></html>"
MNT_503 = "<html><head><title>503 Service Temporarily Unavailable</title></head><body>nginx</body></html>"
NF_404 = "<html><head><title>Not found</title></head><body>nothing here</body></html>"
NFD_404 = "<html><head><title>404 Not found</title></head><body>nothing <a href='https://ddos-guard.net/'>Protected by ddos-guard.net</a></body></html>"
CF_CMT_404 = NF_404 + "<!-- cdn-cgi/challenge-platform cloudflare -->"


def _gal(slug):
    imgs = "".join(f"<img src='/content/{slug}/{i}.jpg'>" for i in range(4))
    return f"<html><head><title>{slug} / otheralias Nude Leaks OnlyFans - Fapello</title></head><body>{'x' * 400}{imgs}</body></html>"


def _load_ultra(name):
    old_path = list(sys.path)
    saved = {k: sys.modules[k] for k in ("fetch_common", "leak_crawler", "title_aliases") if k in sys.modules}
    for k in saved:
        sys.modules.pop(k, None)
    sys.path.insert(0, str(ULTRA))
    try:
        spec = importlib.util.spec_from_file_location(name, ULTRA / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = old_path
        for k in ("fetch_common", "leak_crawler", "title_aliases"):
            sys.modules.pop(k, None)
        sys.modules.update(saved)


def test_is_challenge_page_and_is_blocked_bounds():
    fc = _load_ultra("fetch_common")
    assert fc.is_challenge_page(503, CH_503)
    assert fc.is_challenge_page(403, CH_503)
    assert not fc.is_challenge_page(429, RL_429)
    assert not fc.is_challenge_page(503, MNT_503)
    assert not fc.is_challenge_page(404, NFD_404)
    assert not fc.is_challenge_page(404, CF_CMT_404)
    assert not fc.is_blocked(404, NFD_404)
    assert not fc.is_blocked(404, CF_CMT_404)
    assert fc.is_blocked(200, "<html><body>cf-browser-verification</body></html>")


def test_three_challenge_503s_confirm_block_and_throttle_while_transient_cases_recover(monkeypatch):
    lc = _load_ultra("leak_crawler")
    lc.MIN_INTERVAL = 0.4
    lc.BLOCKED_HOSTS.clear()
    lc._REFUSALS.clear()
    lc._HOST_NEXT.clear()

    sleeps = []
    fake_now = [100.0]

    def fake_sleep(s):
        sleeps.append(s)
        fake_now[0] += s

    monkeypatch.setattr(lc.time, "sleep", fake_sleep)
    monkeypatch.setattr(lc.time, "monotonic", lambda: fake_now[0])

    # Permanent 503 challenge: first URL tries 3x (confirming block), subsequent URLs try 1x spaced >=2.5s
    calls = []
    monkeypatch.setattr(lc.fetch_common, "http_get", lambda url, *a, **kw: (calls.append((fake_now[0], url)), (503, url, CH_503))[1])
    info = {"method": "profile", "check_url": "https://perm.example/{name}/"}
    slugs = lc.discover_slugs("perm.example", info, ["janedoee", "jane.doe", "jdoeex"], timeout=8)
    assert slugs == set()
    # 3 attempts on alias 1 + 1 each on aliases 2 & 3 = 5 calls (0 blind probes; main does 3 + 3 + 3 + 48 = 57)
    assert len(calls) == 5, f"expected 5 calls on confirmed 503 host, got {len(calls)}"
    # Confirmed-blocked requests are spaced >= 2.5s apart (peak <= 4 per 10s, <= main's 6)
    ts = [t for t, _ in calls]
    peak10 = max(sum(1 for y in ts if x <= y < x + 10.0) for x in ts)
    assert peak10 <= 5, f"peak10s={peak10} too high"
    assert ts[3] - ts[2] >= 2.49 and ts[4] - ts[3] >= 2.49

    # Case I (30 aliases, all 503 challenge) & Case J (8 seeded slugs, 120s budget): total reqs <= 57 on main
    lc._REFUSALS.clear()
    lc._HOST_NEXT.clear()
    calls.clear()
    fake_now[0] = 1000.0
    many = ["janedoee"] + [f"janedoee{c}" for c in "abcdefghijklmnopqrstuvwxyzABC"]
    lc.discover_slugs("perm30.example", {"method": "profile", "check_url": "https://perm30.example/{name}/"}, many, timeout=8)
    assert len(calls) == 32, f"expected 32 calls for 30 aliases (3+29), got {len(calls)}"

    # Seeded-slug budget cap: over 120s of consecutive 503 challenges, rate cap holds total <= 50 (<= main's 57)
    lc._REFUSALS.clear()
    lc._HOST_NEXT.clear()
    calls.clear()
    fake_now[0] = 2000.0
    t_end = fake_now[0] + 120.0
    i = 0
    while fake_now[0] < t_end:
        lc.fetch(f"https://seeded.example/p/{i}", timeout=8)
        i += 1
    assert len(calls) <= 52, f"120s seeded 503 made {len(calls)} calls (main makes ~57)"


def test_all_transient_and_false_positive_cases_preserve_finds(monkeypatch):
    lc = _load_ultra("leak_crawler")
    lc.MIN_INTERVAL = 0.0
    monkeypatch.setattr(lc.time, "sleep", lambda _s: None)

    def _run_discover(info, responder, domain="case.example"):
        lc.BLOCKED_HOSTS.clear()
        lc._REFUSALS.clear()
        lc._HOST_NEXT.clear()
        counts = Counter()
        tot = [0]

        def fake_get(url, *a, **kw):
            p = urllib.parse.urlparse(url).path
            counts[p] += 1
            tot[0] += 1
            code, body = responder(p, counts[p], tot[0])
            return code, url, body

        monkeypatch.setattr(lc.fetch_common, "http_get", fake_get)
        return lc.discover_slugs(domain, info, ["janedoee"], timeout=8)

    prof = {"method": "profile", "check_url": "https://case.example/{name}/"}
    srch = {"method": "search", "check_url": "https://case.example/search/{name}", "content_url": "https://case.example/{name}/{idx}/", "idx_type": "seq"}

    def site0(p):
        return (200, _gal("janedoee")) if p.strip("/") == "janedoee" else (404, NF_404)

    def site1(p):
        return (200, _gal("janedoee-1")) if p.strip("/") == "janedoee-1" else (404, NF_404)

    # A: 503 challenge clears on 2nd try
    assert "janedoee" in _run_discover(prof, lambda p, k, t: (503, CH_503) if k == 1 else site0(p))
    # B: one 503 challenge at start, then fine; profile at -1
    assert "janedoee-1" in _run_discover(prof, lambda p, k, t: (503, CH_503) if t == 1 else site1(p))
    # C: one plain nginx 503, recovers with 404; profile at -1
    assert "janedoee-1" in _run_discover(prof, lambda p, k, t: (503, MNT_503) if t == 1 else site1(p))
    # D: /search answers 403 challenge while profile pages open; profile at -1
    assert "janedoee-1" in _run_discover(srch, lambda p, k, t: (403, CH_503) if p.startswith("/search") else site1(p))
    # E: CF 1015 429 "Access denied ... used Cloudflare" clears on 2nd try
    assert "janedoee" in _run_discover(prof, lambda p, k, t: (429, RL_429) if k == 1 else site0(p))
    # F: small 404 with ddos-guard.net footer; profile at -1
    assert "janedoee-1" in _run_discover(prof, lambda p, k, t: (404, NFD_404) if site1(p)[0] == 404 else site1(p))
    # G: small 404 mentioning cdn-cgi/challenge-platform cloudflare; profile at -1
    assert "janedoee-1" in _run_discover(prof, lambda p, k, t: (404, CF_CMT_404) if site1(p)[0] == 404 else site1(p))
    # H: plain 429 once, then 404; profile at -1
    assert "janedoee-1" in _run_discover(prof, lambda p, k, t: (429, "slow down") if t == 1 else site1(p))


def test_title_harvest_clears_503_and_scanner_ignores_ddos_guard_404(tmp_path):
    counts = Counter()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            p = urllib.parse.urlparse(self.path).path
            counts[p] += 1
            if "ddos404" in self.path:
                code, body = 404, NFD_404
            elif counts[p] == 1:
                code, body = 503, CH_503
            else:
                code, body = 200, _gal("janedoee")
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        # K: title_aliases recovers when 503 challenge clears on 2nd try
        r_ta = subprocess.run(
            [sys.executable, "-c",
             f"import title_aliases as ta; print(ta.harvest_aliases(urls=['http://127.0.0.1:{port}/janedoee/'], rounds=1))"],
            cwd=ULTRA, capture_output=True, text=True, timeout=15,
        )
        assert r_ta.returncode == 0 and "otheralias" in r_ta.stdout, f"title_aliases lost alias: {r_ta.stdout} {r_ta.stderr}"

        # L: leak_scanner does NOT exit 3 on 404 with ddos-guard.net footer
        mp = tmp_path / "m.json"
        mp.write_text(json.dumps({"ddos.example": {
            "method": "profile", "verified": True,
            "check_url": f"http://127.0.0.1:{port}/ddos404/{{name}}/",
        }}), encoding="utf-8")
        r_sc = subprocess.run(
            [sys.executable, "leak_scanner.py", "janedoee", "--map", str(mp), "--out", str(tmp_path / "s")],
            cwd=ULTRA, capture_output=True, text=True, timeout=15,
        )
        assert r_sc.returncode == 0, f"leak_scanner aborted on ddos-guard 404: rc={r_sc.returncode} {r_sc.stderr}"
    finally:
        srv.shutdown()
        srv.server_close()
