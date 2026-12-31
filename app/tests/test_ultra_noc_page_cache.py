"""Guards (NOC): per-scan HTTP page cache reuses fetched pages across steps without throttling."""
import importlib.util
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_ultra(names):
    saved_mods = {k: sys.modules.get(k) for k in names}
    saved_path = list(sys.path)
    loaded = {}
    try:
        sys.path.insert(0, str(ULTRA))
        for k in names:
            sys.modules.pop(k, None)
        for k in names:
            spec = importlib.util.spec_from_file_location(k, ULTRA / f"{k}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[k] = mod
            spec.loader.exec_module(mod)
            loaded[k] = mod
        return loaded
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def _start_stub(routes):
    hits = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a):
            pass
        def do_GET(self):
            hits.append(self.path)
            code, body = routes.get(self.path, (404, b""))
            self.send_response(code)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, hits


def test_http_cache_reuses_pages_across_http_get_and_crawler_fetch(tmp_path, monkeypatch):
    mods = _load_ultra(("fetch_common", "leak_crawler"))
    fc, lc = mods["fetch_common"], mods["leak_crawler"]
    assert hasattr(fc, "use_cache"), "fetch_common missing per-scan use_cache"
    monkeypatch.setattr(fc, "_curl", None)

    body_bytes = b"<html><title>janedoee leaks</title><body>" + b"x" * 500 + b"</body></html>"
    srv, hits = _start_stub({"/janedoee/": (200, body_bytes)})
    port = srv.server_address[1]
    sleeps = []
    lc.MIN_INTERVAL = 0.4
    monkeypatch.setattr(lc.time, "sleep", lambda s: sleeps.append(s))

    try:
        url = f"http://127.0.0.1:{port}/janedoee/"
        cache_db = str(tmp_path / "webscan_test.pagecache.sqlite")
        with fc.use_cache(cache_db):
            s1, u1, b1 = fc.http_get(url, max_bytes=250000)
            s2, u2, b2 = lc.fetch(url, timeout=8)
            s3, u3, b3 = lc.fetch(url, timeout=8)
        assert (s1, u1, b1) == (s2, u2, b2) == (s3, u3, b3)
        assert len(hits) == 1, f"expected 1 network fetch with cache, got {len(hits)}"
        assert sleeps == [], f"cache hit must not pay politeness sleep, got {sleeps}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_cache_upgrades_truncated_entry(tmp_path, monkeypatch):
    mods = _load_ultra(("fetch_common",))
    fc = mods["fetch_common"]
    assert hasattr(fc, "use_cache"), "fetch_common missing per-scan use_cache"
    monkeypatch.setattr(fc, "_curl", None)

    srv, hits = _start_stub({"/big/": (200, b"A" * 1000)})
    port = srv.server_address[1]
    try:
        url = f"http://127.0.0.1:{port}/big/"
        cache_db = str(tmp_path / "webscan_trunc.pagecache.sqlite")
        with fc.use_cache(cache_db):
            _, _, b_small = fc.http_get(url, max_bytes=200)
            _, _, b_big = fc.http_get(url, max_bytes=2000)
            _, _, b_big2 = fc.http_get(url, max_bytes=2000)
        assert len(b_small) == 200
        assert len(b_big) == 1000
        assert b_big2 == b_big
        assert len(hits) == 2, f"expected 1 truncated fetch + 1 upgrade fetch, got {len(hits)}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_title_aliases_threads_populate_shared_cache(tmp_path, monkeypatch):
    mods = _load_ultra(("fetch_common", "leak_crawler", "title_aliases"))
    fc, ta = mods["fetch_common"], mods["title_aliases"]
    assert hasattr(fc, "use_cache"), "fetch_common missing per-scan use_cache"
    monkeypatch.setattr(fc, "_curl", None)

    srv, hits = _start_stub({
        "/janedoee/": (200, b"<html><title>janedoee / jane.doe Nude Leaks OnlyFans - Fapello</title></html>")
    })
    port = srv.server_address[1]
    try:
        url = f"http://127.0.0.1:{port}/janedoee/"
        cache_db = str(tmp_path / "ta.pagecache.sqlite")
        with fc.use_cache(cache_db):
            found = ta.harvest_aliases(urls=[url], rounds=1)
            st, _, _ = fc.http_get(url)
        assert "jane.doe" in found
        assert st == 200
        assert len(hits) == 1, f"expected title_aliases worker thread to populate cache, got {len(hits)} calls"
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_cache_never_caches_refusals_or_challenges(tmp_path, monkeypatch):
    mods = _load_ultra(("fetch_common",))
    fc = mods["fetch_common"]
    monkeypatch.setattr(fc, "_curl", None)

    ch = b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
    srv, hits = _start_stub({
        "/c503": (503, ch),
        "/c403": (403, ch),
        "/c429": (429, b"rate limited"),
        "/c200": (200, ch),
    })
    port = srv.server_address[1]
    try:
        cache_db = str(tmp_path / "refusal.pagecache.sqlite")
        with fc.use_cache(cache_db):
            for p in ("/c503", "/c403", "/c429", "/c200"):
                url = f"http://127.0.0.1:{port}{p}"
                fc.http_get(url)
                fc.http_get(url)
        assert len(hits) == 8, f"refusals/challenges must never be cached, got {len(hits)} hits"
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_cache_marks_multibyte_utf8_truncation(tmp_path, monkeypatch):
    mods = _load_ultra(("fetch_common",))
    fc = mods["fetch_common"]
    monkeypatch.setattr(fc, "_curl", None)

    full = ("é" * 150).encode("utf-8")  # 300 bytes, 150 chars
    srv, hits = _start_stub({"/utf8": (200, full)})
    port = srv.server_address[1]
    try:
        url = f"http://127.0.0.1:{port}/utf8"
        cache_db = str(tmp_path / "utf8.pagecache.sqlite")
        with fc.use_cache(cache_db):
            _, _, small = fc.http_get(url, max_bytes=200)  # 100 chars < 200, but truncated at 200 bytes
            _, _, big = fc.http_get(url, max_bytes=1000)
        assert len(small) < 150
        assert len(big) == 150
        assert len(hits) == 2, f"multibyte UTF-8 truncation must trigger re-fetch, got {len(hits)} hits"
    finally:
        srv.shutdown()
        srv.server_close()

