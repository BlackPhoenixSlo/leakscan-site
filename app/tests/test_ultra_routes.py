"""ultra/ on a loopback port with scans off: /asset never serves secrets or source, /qr takes the share-link hosts."""
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


@pytest.fixture(scope="module")
def ultra(tmp_path_factory):
    root = tmp_path_factory.mktemp("ultra") / "app"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*"))
    (root / ".env").write_text("DM_TELEGRAM=not-a-secret\n")
    (root / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen([sys.executable, "live_stream_site.py", "--no-open"], cwd=root, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("ultra did not start")
        yield base
    finally:
        proc.kill()
        proc.wait()


def status(url):
    try:
        return urllib.request.urlopen(url, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.mark.parametrize("path", [".env", "live_stream_site.py", "docker-compose.yml"])
def test_asset_serves_no_secrets_or_source(ultra, path):
    assert status(f"{ultra}/asset?p={urllib.parse.quote(path)}") == 404


def test_asset_serves_images(ultra):
    assert status(f"{ultra}/asset?p=ok.png") == 200


@pytest.mark.parametrize("target,bad", [
    ("https://jackbase.me/leakscan/s/abcDEF123456", False),
    ("http://127.0.0.1:8090/s/abcDEF123456", False),
    ("https://example.com/other/s/abcDEF123456", True),
])
def test_qr_targets(ultra, target, bad):
    # without the optional qrcode package an accepted target answers 404, a refused one is always 400
    assert (status(f"{ultra}/qr?u={urllib.parse.quote(target, safe='')}") == 400) is bad
