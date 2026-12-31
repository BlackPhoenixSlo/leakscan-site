"""Regression guard (NH4 BUG): ultra/docker-compose.yml sets init: true so cancelled-scan orphans are reaped and SIGTERM stops cleanly."""
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
ULTRA = ROOT / "ultra"
COMPOSE = ULTRA / "docker-compose.yml"


def _app_service_block(text: str) -> str:
    m = re.search(r"^services:\s*\n(.*?)(?=^\S|\Z)", text, re.M | re.S)
    assert m, "services: section missing in ultra/docker-compose.yml"
    m_app = re.search(r"^  app:\s*\n(.*?)(?=^  \S|\Z)", m.group(1), re.M | re.S)
    assert m_app, "services.app missing in ultra/docker-compose.yml"
    return m_app.group(1)


def test_ultra_docker_compose_enables_init_reaper():
    """Fails on main: ultra/docker-compose.yml runs live_stream_site.py as PID 1 without init: true, leaving zombies on cancel."""
    block = _app_service_block(COMPOSE.read_text(encoding="utf-8"))
    assert re.search(r"^    init:\s*true(?:\s+#.*)?$", block, re.M), (
        "ultra/docker-compose.yml services.app must set `init: true` so cancelled-scan orphans are reaped"
    )


def _find_tini() -> str | None:
    for cand in ("/usr/bin/docker-init", shutil.which("tini")):
        if cand and os.path.exists(cand):
            return cand
    return None


def _zombies_with_parent(ppid: int) -> list[int]:
    out = []
    for e in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not e.isdigit():
            continue
        try:
            st = open(f"/proc/{e}/stat", encoding="utf-8").read().rsplit(")", 1)[1].split()
            if st[0] == "Z" and int(st[1]) == ppid:
                out.append(int(e))
        except OSError:
            continue
    return out


@pytest.mark.skipif(sys.platform != "linux" or not _find_tini(), reason="needs Linux and docker-init/tini")
def test_docker_init_reaps_orphaned_grandchildren_and_stops_cleanly_on_sigterm(tmp_path):
    """Under docker-init -s (tini), cancelled-scan orphans are reaped (0 zombies) and SIGTERM stops live_stream_site cleanly."""
    tini = _find_tini()
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "pipeline_steps.py").write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.06)'])\n"
        "time.sleep(0.02)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    proc = subprocess.Popen(
        [tini, "-s", "--", sys.executable, str(root / "live_stream_site.py"), "--no-open", "--port", str(port)],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "1", "HOST": "127.0.0.1"},
    )
    try:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        else:
            raise AssertionError("live_stream_site under docker-init did not become healthy")

        for _ in range(4):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/scan",
                data=json.dumps({"handle": "janedoee", "aliases": [], "no_cse": True, "no_variations": True}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                slug = json.loads(r.read()).get("slug", "")
            if slug:
                time.sleep(0.08)
                req2 = urllib.request.Request(f"http://127.0.0.1:{port}/api/scan/cancel?job={slug}", method="POST")
                urllib.request.urlopen(req2, timeout=3).read()
            time.sleep(0.15)
        time.sleep(0.35)
        assert _zombies_with_parent(proc.pid) == [], "docker-init failed to reap orphaned grandchildren"

        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=3.0)
        dt = time.monotonic() - t0
        assert dt < 2.5, f"SIGTERM stop under docker-init took too long ({dt:.2f}s)"
        assert rc in (0, 143, -signal.SIGTERM), f"unexpected exit code on SIGTERM: {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
