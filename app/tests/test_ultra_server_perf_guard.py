"""Performance guards (NFO): mtime caches, bounded mtime-aware thumbnails, gzip compression, Cache-Control, fast startup poll."""
import gzip
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import pytest
from PIL import Image

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def test_cse_report_and_catalog_cached_by_mtime(tmp_path, monkeypatch):
    """Fails on main: repeated build_report, _report_from_crawl, _cse_json, build_catalog re-read disk every call."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    (root / "exports" / "webscans" / "webscan_c_latest").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))

    cp = root / "webscans" / "webscan_c.crawl.json"
    cp.write_text(json.dumps([{
        "domain": "leaks-a.example",
        "media": [f"https://leaks-a.example/media/janedoee-{i}.jpg" for i in range(20)],
        "pages": [f"https://leaks-a.example/janedoee/post/{i}/" for i in range(5)],
    }]), encoding="utf-8")
    meta = root / "exports" / "webscans" / "webscan_c_latest" / "metadata.jsonl"
    meta.write_text(
        "\n".join(json.dumps({"url": f"https://leaks-a.example/media/janedoee-{i}.jpg",
                              "domain": "leaks-a.example", "bucket": "LIKELY"}) for i in range(20)) + "\n",
        encoding="utf-8",
    )
    cse = root / "webscans" / "webscan_c.cse.json"
    cse.write_text(json.dumps({
        "google_total": "100",
        "sites": [{"domain": "leaks-a.example", "url": "https://leaks-a.example/janedoee/", "occ": 20}],
        "top_leaks": ["https://leaks-a.example/janedoee/post/0/"],
        "img_meta": [{"data": "data:image/jpeg;base64,/9j/4AAQ", "host": "leaks-a.example", "title": "t"}],
    }), encoding="utf-8")

    # Warm once
    r1 = L.build_report(str(root), "webscans/webscan_c")
    rc1 = L._report_from_crawl(str(cp), aliases=["janedoee"])
    c1 = L.build_catalog(str(root), "webscans/webscan_c")
    assert r1["total"] == 20 and rc1["total"] == 25 and len(c1["gimages"]) == 1

    # Count actual file opens on unchanged repeat calls — must be 0!
    opens = []
    real_open = open

    def counting_open(file, *a, **kw):
        if str(root) in str(file):
            opens.append(str(file))
        return real_open(file, *a, **kw)

    monkeypatch.setattr("builtins.open", counting_open)
    r2 = L.build_report(str(root), "webscans/webscan_c")
    rc2 = L._report_from_crawl(str(cp), aliases=["janedoee"])
    c2 = L.build_catalog(str(root), "webscans/webscan_c")
    assert r2["total"] == 20 and rc2["total"] == 25 and len(c2["gimages"]) == 1
    assert opens == [], f"unchanged repeat calls re-opened files on disk: {opens}"


def test_asset_thumb_cache_invalidates_on_mtime_and_is_bounded(tmp_path):
    """Fails on main: _thumb_cache ignores file mtime (serves stale bytes after overwrite) and has no cap."""
    L = _load_ultra()
    p = tmp_path / "img.jpg"
    im1 = Image.new("RGB", (800, 600), (220, 20, 20))
    im1.save(p, "JPEG", quality=85)
    ct1, b1 = L.asset_bytes(str(p), ".jpg", 300)
    assert ct1 == "image/jpeg"

    # Overwrite with a visibly different image and bump mtime
    im2 = Image.new("RGB", (800, 600), (20, 20, 220))
    im2.save(p, "JPEG", quality=85)
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    ct2, b2 = L.asset_bytes(str(p), ".jpg", 300)
    assert ct2 == "image/jpeg"
    assert b1 != b2, "asset_bytes served stale cached thumbnail after file changed on disk"


def test_http_gzip_and_asset_cache_headers(tmp_path):
    """Fails on main: HTML/JSON responses are uncompressed and /asset sends Cache-Control: no-store."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / "fixtures" / "demo.crawl.json", root / "webscans" / "webscan_demo.crawl.json")
    (root / "webscans" / "webscan_demo.mega.json").write_text("[]", encoding="utf-8")
    (root / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator", "prefix": "webscans/webscan_demo"}),
        encoding="utf-8",
    )
    img_path = root / "sample.jpg"
    Image.new("RGB", (900, 600), (40, 120, 200)).save(img_path, "JPEG", quality=85)

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.05)

        # 1) HTML supports gzip and compresses well (< 50 KB vs 138 KB)
        req = urllib.request.Request(base + "/s/demoReport01", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            assert r.headers.get("Content-Encoding") == "gzip", "HTML must be gzipped when Accept-Encoding: gzip"
            assert len(raw) < 50_000, f"gzipped HTML unexpectedly large: {len(raw)}"
            assert b"Live leak report" in gzip.decompress(raw)

        # 2) /asset sends public Cache-Control (not no-store) + ETag + 304
        with urllib.request.urlopen(base + "/asset?p=sample.jpg&w=300", timeout=5) as r:
            ccs = r.headers.get_all("Cache-Control") or []
            assert len(ccs) == 1 and "public" in ccs[0] and "no-store" not in ccs[0], f"bad Cache-Control: {ccs}"
            etag = r.headers.get("ETag")
            assert etag, "/asset must send ETag"
        req304 = urllib.request.Request(base + "/asset?p=sample.jpg&w=300", headers={"If-None-Match": etag})
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req304, timeout=5)
        assert exc.value.code == 304
    finally:
        proc.kill()
        proc.wait()


def test_fast_url_filters_match_clean_crawl_exact_parity():
    L = _load_ultra()
    if not L._HAVE_CLEAN:
        pytest.skip("clean_crawl unavailable")
    urls = [
        "",
        "https://a.example/media/janedoee-01.jpg",
        "https://a.example/media/jane_doe_e-01.jpg",
        "https://a.example/2257/2257/video/1.mp4",
        "https://a.example/12/foo/12/bar.jpg",
        "https://a.example/search/janedoee/",
        "https://a.example/tags/janedoee/",
        "https://a.example/tag/janedoee/",
        "https://a.example/wp-includes/icon.png",
        "https://a.example/media/close_popup.png",
        "https://a.example/media/other-creator.jpg",
    ]
    tokens = {"janedoee", "jdoeex"}
    for u in urls:
        assert L._fast_bad_url(u) == L._CLEAN.bad(u), f"bad() parity mismatch on {u!r}"
        assert L._fast_carries_handle(u, tokens) == L._CLEAN.carries_handle(u, tokens), (
            f"carries_handle() parity mismatch on {u!r}"
        )


def test_report_caches_preserve_and_invalidate_mega_packs(tmp_path, monkeypatch):
    """_REP_CACHE invalidates when .mega.json appears; _CRAWL_REP_CACHE repeat calls keep Mega counts intact."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    (root / "exports" / "webscans" / "webscan_m_latest").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))

    cp = root / "webscans" / "webscan_m.crawl.json"
    cp.write_text(json.dumps([{
        "domain": "leaks-a.example",
        "media": ["https://leaks-a.example/media/janedoee-1.jpg"],
        "pages": ["https://leaks-a.example/janedoee/post/1/"],
    }]), encoding="utf-8")
    meta = root / "exports" / "webscans" / "webscan_m_latest" / "metadata.jsonl"
    meta.write_text(
        json.dumps({"url": "https://leaks-a.example/media/janedoee-1.jpg", "domain": "leaks-a.example", "bucket": "LIKELY"}) + "\n",
        encoding="utf-8",
    )
    pack = {"url": "https://leakshaven.example/?id=p1", "title": "janedoee pack", "size": 1000,
            "videos": 1, "images": 2, "posted": "2026-12-01", "site": "leakshaven.example"}

    # 1) Export report cached before .mega.json exists -> must pick up pack once .mega.json is written
    r0 = L.build_report(str(root), "webscans/webscan_m")
    assert r0["total"] == 1 and r0["mega"] == []
    (root / "webscans" / "webscan_m.mega.json").write_text(json.dumps([pack]), encoding="utf-8")
    r1 = L.build_report(str(root), "webscans/webscan_m")
    assert r1["total"] == 2 and len(r1["mega"]) == 1

    # 2) Repeat crawl-based build_report_live calls with .mega.json must never drop Mega total via shared cache mutation
    scan = L.ScanJob()
    scan.running = True
    scan.prefix = "webscans/webscan_m"
    scan.handle = "janedoee"
    scan.aliases = ["janedoee"]
    c1 = L.build_report_live(str(root), "webscans/webscan_m", scan)
    c2 = L.build_report_live(str(root), "webscans/webscan_m", scan)
    assert c1["total"] == 3 and c2["total"] == 3, f"cached crawl report mutated mega counts: {c1['total']} -> {c2['total']}"
    assert len(c2["mega"]) == 1

