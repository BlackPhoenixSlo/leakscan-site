"""fetch_common over curl_cffi: same answers as the stdlib path, and a huge body is cut, not swallowed."""
import importlib.util
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("curl_cffi")
_spec = importlib.util.spec_from_file_location(
    "ultra_fetch_common_curl", Path(__file__).resolve().parents[2] / "ultra" / "fetch_common.py")
fetch_common = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_common)
BIG = 60_000_000


@pytest.fixture()
def srv():
    class H(BaseHTTPRequestHandler):
        sent = 0

        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/go":
                self.send_response(302)
                self.send_header("location", "/ok")
                self.send_header("content-length", "0")
                self.end_headers()
                return
            if self.path == "/big":
                self.send_response(200)
                self.send_header("content-length", str(BIG))
                self.end_headers()
                try:
                    for _ in range(BIG // 100_000):
                        self.wfile.write(b"x" * 100_000)
                        H.sent += 100_000
                except OSError:
                    pass
                return
            body = "<title>caf\u00e9</title>".encode()
            self.send_response(403 if self.path == "/no" else 200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}", H
    s.shutdown()
    s.server_close()


@pytest.mark.parametrize("path", ["/ok", "/no", "/go"])
def test_same_answer_as_urllib(srv, monkeypatch, path):
    base, _ = srv
    assert fetch_common.BACKEND == "curl_cffi"
    got = fetch_common.http_get(base + path)
    monkeypatch.setattr(fetch_common, "_curl", None)
    assert got == fetch_common.http_get(base + path)


def test_big_body_is_cut(srv):
    base, h = srv
    status, _, body = fetch_common.http_get(base + "/big", max_bytes=50_000)
    assert status == 200 and len(body) == 50_000
    assert h.sent < BIG // 2


def test_dead_host_is_status_0():
    assert fetch_common.http_get("http://127.0.0.1:1/x", timeout=3) == (0, "http://127.0.0.1:1/x", "")
