"""Guard (NOC BUG): don't retry bot-challenge 503s or run blind probes on bot-blocked hosts."""
import importlib.util
import pathlib
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_ultra_crawler():
    saved_mods = {k: sys.modules.get(k) for k in ("fetch_common", "leak_crawler")}
    saved_path = list(sys.path)
    try:
        sys.path.insert(0, str(ULTRA))
        for k in ("fetch_common", "leak_crawler"):
            sys.modules.pop(k, None)
        fc_spec = importlib.util.spec_from_file_location("fetch_common", ULTRA / "fetch_common.py")
        fc = importlib.util.module_from_spec(fc_spec)
        sys.modules["fetch_common"] = fc
        fc_spec.loader.exec_module(fc)

        lc_spec = importlib.util.spec_from_file_location("leak_crawler", ULTRA / "leak_crawler.py")
        lc = importlib.util.module_from_spec(lc_spec)
        sys.modules["leak_crawler"] = lc
        lc_spec.loader.exec_module(lc)
        return fc, lc
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_fetch_does_not_retry_bot_challenge_503(monkeypatch):
    fc, lc = _load_ultra_crawler()
    calls, sleeps = [], []
    cf_body = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"

    monkeypatch.setattr(fc, "http_get", lambda url, timeout=15, extra_headers=None, max_bytes=900000: (calls.append(url) or 503, url, cf_body))
    monkeypatch.setattr(lc.time, "sleep", lambda s: sleeps.append(s))

    st, _, _ = lc.fetch("https://blocked.example/janedoee/", timeout=8, retries=2)
    assert st == 503
    assert len(calls) == 1, f"expected 1 call on CF 503 challenge, got {len(calls)}"
    assert sleeps == [], f"expected 0 backoff sleeps on CF 503 challenge, got {sleeps}"


def test_fetch_still_retries_plain_503(monkeypatch):
    fc, lc = _load_ultra_crawler()
    calls, sleeps = [], []

    monkeypatch.setattr(fc, "http_get", lambda url, timeout=15, extra_headers=None, max_bytes=900000: (calls.append(url) or 503, url, "Service Temporarily Unavailable"))
    monkeypatch.setattr(lc.time, "sleep", lambda s: sleeps.append(s))

    st, _, _ = lc.fetch("https://busy.example/janedoee/", timeout=8, retries=2)
    assert st == 503
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_discover_slugs_skips_blind_probes_when_host_blocked(monkeypatch):
    fc, lc = _load_ultra_crawler()
    lc.BLOCKED_HOSTS.clear()
    lc.KNOWN_SLUGS.clear()
    calls = []
    cf_body = "<html><head><title>Attention Required! | Cloudflare</title></head><body>Access denied</body></html>"

    monkeypatch.setattr(fc, "http_get", lambda url, timeout=15, extra_headers=None, max_bytes=900000: (calls.append(url) or 403, url, cf_body))
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)

    info = {"method": "profile", "check_url": "https://blocked.example/{name}/"}
    slugs = lc.discover_slugs("blocked.example", info, ["janedoee", "jane.doe", "jdoeex"], timeout=8)
    assert slugs == set()
    assert len(calls) == 3, f"expected only 3 alias checks on blocked host (0 blind probes), got {len(calls)}"


def test_discover_slugs_keeps_blind_probes_on_plain_404(monkeypatch):
    fc, lc = _load_ultra_crawler()
    lc.BLOCKED_HOSTS.clear()
    lc.KNOWN_SLUGS.clear()
    calls = []

    def fake_get(url, timeout=15, extra_headers=None, max_bytes=900000):
        calls.append(url)
        if url.endswith("/janedoee-1/"):
            return 200, url, "<html><body>janedoee gallery</body></html>"
        return 404, url, "<html><title>Not found</title></html>"

    monkeypatch.setattr(fc, "http_get", fake_get)
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)

    info = {"method": "profile", "check_url": "https://plain404.example/{name}/"}
    slugs = lc.discover_slugs("plain404.example", info, ["janedoee"], timeout=8)
    assert "janedoee-1" in slugs
    assert len(calls) >= 2
