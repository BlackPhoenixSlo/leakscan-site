"""Guard tests (NFO): inline report bootstrap on /s/<slug>, XSS escaping, and skip_snap SSE dedup."""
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

import pytest

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _start_ultra(root):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "SCAN_ENABLED": "0",
    }
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1)
            return proc, port, base
        except OSError:
            time.sleep(0.05)
    proc.kill()
    proc.wait()
    pytest.fail("ultra did not start")


def _setup_demo_root(tmp_path, handle="democreator", aliases=None):
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / "fixtures" / "demo.crawl.json", root / "webscans" / "webscan_demo.crawl.json")
    (root / "webscans" / "webscan_demo.mega.json").write_text(
        json.dumps([{"url": "https://leakshaven.example/?id=boot-1", "title": "democreator pack",
                     "size": 1_000_000_000, "videos": 2, "images": 3, "posted": "2026-12-01",
                     "site": "leakshaven.example"}]),
        encoding="utf-8",
    )
    (root / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": handle, "aliases": aliases or [handle], "prefix": "webscans/webscan_demo"}),
        encoding="utf-8",
    )
    return root


def test_report_html_embeds_xss_safe_init_snapshot_and_sse_skips_duplicate(tmp_path):
    """Finished /s/<slug> embeds XSS-escaped __init JSON; /api/stream?skip_snap=1 avoids duplicate snapshot."""
    xss_alias = 'demo</script><img src=x onerror=1>&test'
    root = _setup_demo_root(tmp_path, handle="democreator", aliases=["democreator", xss_alias])
    proc, port, base = _start_ultra(root)
    try:
        # 1. Landing page / has no __init tag
        home = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
        assert 'id="__init"' not in home

        # 2. /s/<slug> embeds __init JSON, gzipped when requested, with </script> escaped
        req = urllib.request.Request(f"{base}/s/demoReport01", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.headers.get("Content-Encoding") == "gzip"
            html = gzip.decompress(r.read()).decode("utf-8")
        m = re.search(r'<script id="__init" type="application/json">(.*?)</script>', html, re.S)
        assert m, "__init bootstrap script missing from /s/<slug>"
        raw_json = m.group(1)
        assert "</script>" not in raw_json and "<img" not in raw_json
        snap = json.loads(raw_json)
        assert snap["total"] == 66
        assert snap["report"]["phase"] == "done"
        assert snap["report"]["handle"] == "democreator"
        assert xss_alias in snap["report"]["aliases"]
        assert len(snap["report"].get("mega") or []) == 1
        assert snap["report"]["mega"][0]["url"] == "https://leakshaven.example/?id=boot-1"

        # 3. /api/stream?skip_snap=1 with matching seq/ver skips resending snapshot
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            q = f"/api/stream?job=demoReport01&skip_snap=1&after={snap['seq']}&after_ver={snap['_ver']}"
            s.sendall(f"GET {q} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii"))
            buf = b""
            deadline = time.monotonic() + 1.0
            while b"\r\n\r\n" not in buf or b"\n\n" not in buf.split(b"\r\n\r\n", 1)[-1]:
                if time.monotonic() > deadline:
                    break
                rdy, _, _ = select.select([s], [], [], 0.1)
                if rdy:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            body = buf.split(b"\r\n\r\n", 1)[1].decode("utf-8", "replace")
            assert body.startswith(": ok\n\n"), f"expected : ok comment when skipping snapshot, got {body[:120]!r}"
            assert "event: snapshot" not in body
        finally:
            s.close()

        # 4. /api/stream?skip_snap=1 with stale seq STILL sends full snapshot
        s2 = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            q2 = "/api/stream?job=demoReport01&skip_snap=1&after=0&after_ver=0"
            s2.sendall(f"GET {q2} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii"))
            buf2 = b""
            deadline = time.monotonic() + 2.0
            while b"event: snapshot" not in buf2 and time.monotonic() < deadline:
                rdy, _, _ = select.select([s2], [], [], 0.1)
                if rdy:
                    chunk = s2.recv(65536)
                    if not chunk:
                        break
                    buf2 += chunk
            assert b"event: snapshot" in buf2
        finally:
            s2.close()
    finally:
        proc.kill()
        proc.wait()


def test_report_html_streams_assets_tag_after_main_script(tmp_path):
    """When assets exist, __init stays lean before the main <script> and __assets streams right after it."""
    root = _setup_demo_root(tmp_path)
    (root / "webscans" / "webscan_demo.cse.json").write_text(
        json.dumps({
            "img_meta": [
                {"data": "data:image/jpeg;base64,/9j/4AAQ", "host": "site01.example", "title": "leak</script>title"}
            ]
        }),
        encoding="utf-8",
    )
    proc, port, base = _start_ultra(root)
    try:
        req = urllib.request.Request(f"{base}/s/demoReport01", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.headers.get("Content-Encoding") == "gzip"
            html = gzip.decompress(r.read()).decode("utf-8")
        m_init = re.search(r'<script id="__init" type="application/json">(.*?)</script>', html, re.S)
        m_assets = re.search(r'<script id="__assets" type="application/json">(.*?)</script>', html, re.S)
        assert m_init and m_assets, "both __init and __assets tags must be present when assets exist"
        assert m_init.start() < html.index("window.__bootAssets=") < m_assets.start(), (
            "__init must precede main <script> and __assets must follow it"
        )
        snap = json.loads(m_init.group(1))
        assert "assets" not in snap and snap.get("assets_streamed") is True
        assert "</script>" not in m_assets.group(1)
        assets = json.loads(m_assets.group(1))
        assert len(assets.get("gimages") or []) == 1
        assert assets["gimages"][0]["title"] == "leak</script>title"
    finally:
        proc.kill()
        proc.wait()


def test_reopened_report_page_is_never_an_older_version(tmp_path):
    """seq caps at the feed sample and ver restarts after eviction, so the boot page must be keyed on content."""
    root = _setup_demo_root(tmp_path)
    media = [f"https://site01.example/media/democreator-{i:04d}.jpg" for i in range(400)]
    (root / "webscans" / "webscan_demo.crawl.json").write_text(
        json.dumps([{"domain": "site01.example", "media": media, "pages": []}]), encoding="utf-8")
    script = r"""
import json, re, threading, urllib.request
import live_stream_site as L
srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"
def packs():
    html = urllib.request.urlopen(base + "/s/demoReport01", timeout=10).read().decode()
    snap = json.loads(re.search(r'<script id="__init" type="application/json">(.*?)</script>', html, re.S).group(1))
    return snap["seq"], len(snap["report"]["mega"])
mega = "webscans/webscan_demo.mega.json"
pack = open(mega).read()
open(mega, "w").write("[]")
first = packs()
open(mega, "w").write(pack)
with L.SESSIONS_LOCK:
    L.SESSIONS.clear()
second = packs()
assert first == (240, 0) and second == (240, 1), (first, second)
"""
    r = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=30,
                       env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "0"})
    assert r.returncode == 0, r.stderr
