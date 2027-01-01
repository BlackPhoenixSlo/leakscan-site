"""Regression tests (NJC BUG B01): Hub.snapshot() and _empty_report() preserve report['monthly']."""
import importlib.util
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_L():
    saved = list(sys.path)
    sys.path.insert(0, str(ULTRA))
    try:
        spec = importlib.util.spec_from_file_location("njc_b01_ls", ULTRA / "live_stream_site.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = saved


def test_b01_hub_snapshot_preserves_monthly():
    """Fails on main: Hub.snapshot() drops 'monthly' from the report whitelist."""
    L = _load_L()
    empty = L._empty_report(["janedoee"])
    assert "monthly" in empty and empty["monthly"] == 0

    hub = L.Hub()
    rep = L._empty_report(["janedoee"])
    rep["likely"] = 1200
    rep["total"] = 1200
    L._augment_report(rep, "webscans/webscan_m")
    assert rep["quote"] == 370 and rep["monthly"] == 220

    hub.set_report(rep, [])
    snap = hub.snapshot()
    assert snap["report"].get("monthly") == 220, f"Hub.snapshot dropped monthly: {snap['report']}"


def test_b01_live_api_state_returns_monthly(tmp_path):
    """End-to-end /api/state check: demo report (65 leaks -> €250 quote -> €200/mo) includes monthly=200."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", "exports", "campaigns", ".env*", "__pycache__"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / "fixtures" / "demo.crawl.json", root / "webscans" / "webscan_demo.crawl.json")
    (root / "webscans" / "webscan_demo.mega.json").write_text("[]", encoding="utf-8")
    (root / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator", "prefix": "webscans/webscan_demo"}),
        encoding="utf-8",
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen([sys.executable, "live_stream_site.py", "--no-open"],
                            cwd=str(root), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        st = json.loads(urllib.request.urlopen(f"{base}/api/state?job=demoReport01", timeout=5).read())
        assert st["report"]["quote"] == 250
        assert st["report"].get("monthly") == 200, f"/api/state missing monthly: {st['report']}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
            proc.wait()
