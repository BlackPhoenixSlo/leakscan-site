"""Guards (NFO): lean SSE snapshot (no 10k-link by_domain dump), /api/domain-links on-demand endpoint, streaming gzip SSE."""
import gzip
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import zlib

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def test_hub_snapshot_caps_by_domain_preview_on_large_report():
    """Fails on main: Hub.snapshot(include_assets=True) dumps all 10,000 links into SSE snapshot."""
    L = _load_ultra()
    hub = L.Hub()
    domains = []
    by_dom = {}
    for i in range(60):
        dom = f"site{i + 1:02d}.example"
        links = [{"url": f"https://{dom}/p/{k}", "kind": "page" if k == 0 else "image", "bucket": "LIKELY"}
                 for k in range(200)]
        domains.append({"domain": dom, "n": len(links), "likely": len(links)})
        by_dom[dom] = links
    hub.set_report({
        "likely": 12000, "possible": 0, "total": 12000, "pages": 60, "direct_media": 11940,
        "domains": domains, "by_domain": by_dom, "aliases": ["janedoee"], "phase": "done",
        "cse_sites": [], "top_leaks": [], "google_total": 0, "handle": "janedoee",
        "n_hosting": 60, "n_sites": 60, "quote": 500,
    }, [])

    snap = hub.snapshot(include_assets=True)
    total_preview_links = sum(len(v) for v in snap["by_domain"].values())
    assert total_preview_links <= 60 * 6, (
        f"SSE snapshot by_domain dumped {total_preview_links} links (expected lean per-domain preview <= 360)"
    )
    # Every domain (including #51-60) still gets representative page + image preview links
    assert len(snap["by_domain"]) == 60
    assert any(x["kind"] == "page" for x in snap["by_domain"]["site60.example"])
    assert any(x["kind"] == "image" for x in snap["by_domain"]["site60.example"])


def test_domain_links_endpoint_and_gzip_sse(tmp_path):
    """Fails on main: /api/domain-links returns 404 and /api/stream ignores Accept-Encoding: gzip."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / "fixtures" / "demo.crawl.json", root / "webscans" / "webscan_demo.crawl.json")
    (root / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator", "prefix": "webscans/webscan_demo"}),
        encoding="utf-8",
    )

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

        # 1) /api/domain-links returns full link list for leaks-a.example (30 links in demo fixture)
        data = json.loads(urllib.request.urlopen(f"{base}/api/domain-links?job=demoReport01&d=leaks-a.example", timeout=5).read())
        assert data["domain"] == "leaks-a.example"
        assert len(data["links"]) == 30, f"expected 30 links for leaks-a.example, got {len(data['links'])}"

        # 2) /api/stream supports streaming gzip with Z_SYNC_FLUSH
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            s.sendall(
                b"GET /api/stream?job=demoReport01 HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\nAccept-Encoding: gzip\r\nConnection: close\r\n\r\n"
            )
            buf = b""
            hdr_raw = b""
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            decoded = b""
            deadline = time.monotonic() + 5.0
            while b"\n\n" not in decoded and time.monotonic() < deadline:
                rdy, _, _ = select.select([s], [], [], 0.2)
                if not rdy:
                    continue
                chunk = s.recv(65536)
                if not chunk:
                    break
                if not hdr_raw:
                    buf += chunk
                    if b"\r\n\r\n" in buf:
                        hdr_raw, rest = buf.split(b"\r\n\r\n", 1)
                        assert b"content-encoding: gzip" in hdr_raw.lower(), f"SSE not gzipped: {hdr_raw!r}"
                        if rest:
                            decoded += decomp.decompress(rest)
                else:
                    decoded += decomp.decompress(chunk)
            assert b"event: snapshot" in decoded, f"missing snapshot event in gzipped SSE: {decoded[:200]!r}"
        finally:
            s.close()
    finally:
        proc.kill()
        proc.wait()


def test_render_groups_is_lazy_on_toggle():
    """Fails on main: renderGroups eagerly renders up to 800 <li> elements per collapsed domain."""
    src = open(os.path.join(ULTRA, "live_stream_site.py"), encoding="utf-8").read()
    m = re.search(r"function renderGroups\([^)]*\)\{(.*?)\n\}", src, re.S)
    assert m, "renderGroups not found"
    body = m.group(1)
    assert "/api/domain-links" in src, "page must fetch /api/domain-links on demand"
    assert "addEventListener('toggle'" in body, "renderGroups must populate domain links lazily on <details> toggle"
    assert "shortUrl" not in body, "renderGroups must not eagerly build link <li> HTML for collapsed domains"
