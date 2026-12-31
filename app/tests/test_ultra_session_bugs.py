"""Regression tests (NFO BUG): cold /s/<slug> hydrate, SSE asset notifications, no duplicate /api/assets."""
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


def _setup_demo_root(tmp_path):
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / "fixtures" / "demo.crawl.json", root / "webscans" / "webscan_demo.crawl.json")
    (root / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator", "prefix": "webscans/webscan_demo"}),
        encoding="utf-8",
    )
    return root


def test_cold_api_state_is_hydrated_on_first_request(tmp_path):
    """Fails on main: session_get() returns an empty Hub before producer_session finishes."""
    root = _setup_demo_root(tmp_path)
    proc, _port, base = _start_ultra(root)
    try:
        data = json.loads(urllib.request.urlopen(f"{base}/api/state?job=demoReport01", timeout=5).read())
        assert data["total"] == 65, f"cold /api/state returned unhydrated total={data['total']}"
        assert data["report"]["phase"] == "done"
        assert data["report"]["handle"] == "democreator"
    finally:
        proc.kill()
        proc.wait()


def test_cold_sse_first_snapshot_is_hydrated(tmp_path):
    """Fails on main: cold /api/stream sends an empty phase-idle snapshot first."""
    root = _setup_demo_root(tmp_path)
    proc, port, _base = _start_ultra(root)
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            s.sendall(b"GET /api/stream?job=demoReport01 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            buf = b""
            deadline = time.monotonic() + 5.0
            while b"\n\n" not in buf.split(b"\r\n\r\n", 1)[-1] and time.monotonic() < deadline:
                rdy, _, _ = select.select([s], [], [], 0.2)
                if rdy:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            body = buf.split(b"\r\n\r\n", 1)[1].decode("utf-8", "replace")
            first_frame = body.split("\n\n", 1)[0]
            assert "event: snapshot" in first_frame
            m = re.search(r"^data:\s*(.+)$", first_frame, re.M)
            assert m, f"no data line in snapshot: {first_frame[:200]}"
            snap = json.loads(m.group(1))
            assert snap["total"] == 65, f"cold SSE snapshot returned total={snap['total']}"
            assert snap["report"]["phase"] == "done"
        finally:
            s.close()
    finally:
        proc.kill()
        proc.wait()


def test_hub_asset_update_wakes_sse_waiter():
    """Fails on main: updating hub.assets does not advance state version or wake SSE consumers."""
    sys.path.insert(0, ULTRA)
    try:
        import live_stream_site as L
    finally:
        sys.path.pop(0)

    hub = L.Hub()
    assert hasattr(hub, "set_assets") and hasattr(hub, "wait_after_state"), (
        "Hub must provide set_assets and wait_after_state so asset growth pushes SSE batches"
    )
    v0 = hub._ver
    hub.set_assets({"gallery": [{"domain": "a.example", "src": "x.jpg"}], "cse": [], "grids": [], "linkcards": [], "gimages": []})
    new, cur, cur_ver, done = hub.wait_after_state(0, v0, timeout=0.05)
    assert cur_ver > v0, "set_assets must advance state version so waiting SSE stream pushes immediately"


def test_on_snapshot_avoids_duplicate_assets_fetch():
    """Fails on main: onSnapshot calls setStatus(s) before syncing _assetSig, triggering duplicate /api/assets."""
    src = open(os.path.join(ULTRA, "live_stream_site.py"), encoding="utf-8").read()
    m = re.search(r"function onSnapshot\(e\)\{(.*?)\n\}", src, re.S)
    assert m, "onSnapshot not found"
    body = m.group(1)
    assert "_assetSig=" in body, "onSnapshot must sync _assetSig from snapshot before setStatus triggers refreshAssetsIfGrew"
