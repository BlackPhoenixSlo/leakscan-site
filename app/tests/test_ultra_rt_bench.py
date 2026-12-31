"""Smoke tests for tools/bench_ultra_rt.py (NRT): proxy drop/retarget, stats diff, latency helper."""
import pathlib
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import bench_ultra_rt as rt
from ultra_bench_common import ReuseThreadingHTTPServer, free_port


def test_cuttable_proxy_drops_sse_and_retargets():
    """CuttableWireProxy cuts live SSE connections cleanly and can retarget to a restarted server port."""
    stop_stream = threading.Event()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_tag = "v1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/api/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                try:
                    self.wfile.write(f"event: snapshot\ndata: {{\"v\":\"{self.server_tag}\"}}\n\n".encode())
                    self.wfile.flush()
                    stop_stream.wait(timeout=5)
                except OSError:
                    pass
            else:
                body = self.server_tag.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    class H2(H):
        server_tag = "v2"

    p1, p2 = free_port(), free_port()
    s1 = ReuseThreadingHTTPServer(("127.0.0.1", p1), H)
    s2 = ReuseThreadingHTTPServer(("127.0.0.1", p2), H2)
    threading.Thread(target=s1.serve_forever, daemon=True).start()
    threading.Thread(target=s2.serve_forever, daemon=True).start()
    proxy = rt.CuttableWireProxy("127.0.0.1", p1)
    proxy.start()
    try:
        # Open SSE stream through proxy
        cs = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
        cs.sendall(b"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")
        buf = b""
        deadline = time.monotonic() + 3.0
        while b"\n\n" not in buf.split(b"\r\n\r\n", 1)[-1] and time.monotonic() < deadline:
            c = cs.recv(4096)
            if not c:
                break
            buf += c
        assert b"event: snapshot" in buf and b'"v1"' in buf

        # Cut SSE mid-stream
        dropped = proxy.drop_sse("/api/stream")
        assert dropped == 1
        cs.settimeout(2.0)
        assert cs.recv(4096) == b""
        cs.close()

        # Retarget to restarted server s2
        proxy.set_target("127.0.0.1", p2)
        cs2 = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
        cs2.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        resp = b""
        while True:
            c = cs2.recv(4096)
            if not c:
                break
            resp += c
        cs2.close()
        assert resp.endswith(b"v2")
    finally:
        stop_stream.set()
        proxy.stop()
        s1.shutdown()
        s1.server_close()
        s2.shutdown()
        s2.server_close()


def test_leak_latency_and_stats_diff_helpers():
    markers = [
        {"event": "burst", "step": 1, "ts": 100.0, "total": 175},
        {"event": "burst", "step": 2, "ts": 100.5, "total": 200},
    ]
    timeline = [
        {"n": 150, "wallMs": 99900},
        {"n": 175, "wallMs": 100250},
        {"n": 200, "wallMs": 100950},
    ]
    lat = rt._compute_leak_latencies(markers, timeline)
    assert lat["samples"] == 2
    assert lat["leak_visible_p50_ms"] == 350.0
    assert lat["leak_visible_max_ms"] == 450.0

    d = rt._diff_stats({"crawl_file_opens": 2, "build_report_live_calls": 5},
                       {"crawl_file_opens": 7, "build_report_live_calls": 15})
    assert d == {"build_report_live_calls": 10, "crawl_file_opens": 5}


def test_sigterm_runs_the_cleanup(tmp_path):
    """A stopped run (suite-slot, timeout) must remove its temp dir and servers; without a handler SIGTERM skips every finally."""
    r = subprocess.run([sys.executable, "-c", """
import os, signal, sys, time, types
sys.path.insert(0, sys.argv[1])
pw = types.ModuleType("playwright.sync_api"); pw.sync_playwright = None
sys.modules["playwright"], sys.modules["playwright.sync_api"] = types.ModuleType("playwright"), pw
import bench_ultra_rt as rt
def stop(_cache):
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(5)
rt.start_stub_server = stop
sys.argv = ["bench_ultra_rt.py"]
rt.main()
""", str(ROOT / "tools")], capture_output=True, text=True, timeout=20, env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path)})
    assert r.returncode == 143, (r.returncode, r.stderr[-400:])
    assert list(tmp_path.iterdir()) == []
