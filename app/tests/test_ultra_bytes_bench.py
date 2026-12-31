"""Unit tests for tools/bench_ultra_bytes.py (WireMeterProxy and HTML part breakdown)."""
import gzip
import http.server
import pathlib
import sys
import threading
import urllib.error
import urllib.request
import zlib

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import bench_ultra_bytes as B  # noqa: E402


def test_analyze_html_parts_splits_css_js_init_and_assets():
    html = (
        '<!doctype html><html><head><style>body{color:red}</style></head><body>'
        '<script id="__init" type="application/json">{"total":10}</script>\n'
        '<script>\nconsole.log(1);\n</script>'
        '<script src="/static/app.abc12345.js"></script>'
        '<script id="__assets" type="application/json">{"gallery":[1,2]}</script>'
        '</body></html>'
    ).encode("utf-8")
    parts = B._analyze_html_parts(html)
    assert parts["css_raw"] == len(b"body{color:red}")
    assert parts["js_raw"] == len(b"\nconsole.log(1);\n")
    assert parts["init_raw"] == len(b'{"total":10}')
    assert parts["assets_raw"] == len(b'{"gallery":[1,2]}')
    assert parts["jscss_raw"] == parts["css_raw"] + parts["js_raw"]


def test_wire_meter_proxy_counts_gzip_304_and_sse():
    raw_json = (b'{"ok":true,"pad":"' + b"x" * 2048 + b'"}')
    gz_json = gzip.compress(raw_json, compresslevel=6)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/gz":
                if self.headers.get("If-None-Match") == '"v1"':
                    self.send_response(304)
                    self.send_header("ETag", '"v1"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("ETag", '"v1"')
                self.send_header("Content-Length", str(len(gz_json)))
                self.end_headers()
                self.wfile.write(gz_json)
            elif self.path == "/sse":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Connection", "close")
                self.end_headers()
                comp = zlib.compressobj(5, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
                for frame in (b"event: snapshot\ndata: {\"a\":1}\n\n", b": ping\n\n"):
                    self.wfile.write(comp.compress(frame) + comp.flush(zlib.Z_SYNC_FLUSH))
                self.wfile.write(comp.flush(zlib.Z_FINISH))
                self.wfile.flush()
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    proxy = B.WireMeterProxy("127.0.0.1", srv.server_port)
    proxy.start()
    try:
        proxy.reset_records("load")
        with urllib.request.urlopen(f"{proxy.base_url}/gz", timeout=5) as r:
            body = r.read()
            assert body == gz_json
        req304 = urllib.request.Request(f"{proxy.base_url}/gz", headers={"If-None-Match": '"v1"'})
        try:
            urllib.request.urlopen(req304, timeout=5)
            assert False, "expected 304"
        except urllib.error.HTTPError as e:
            assert e.code == 304
        with urllib.request.urlopen(f"{proxy.base_url}/sse", timeout=5) as r:
            r.read()

        summary = B._summarize_records(proxy.snapshot_records(), epoch="load")
        gz_ent = summary["by_route"]["/gz"]
        assert gz_ent["reqs"] == 2
        assert gz_ent["status_304"] == 1
        assert gz_ent["wire_body_bytes"] == len(gz_json)
        assert gz_ent["raw_body_bytes"] == len(raw_json)
        assert summary["sse_events"]["/sse [snapshot]"]["count"] == 1
        assert summary["sse_events"]["/sse [:ping]"]["count"] == 1
    finally:
        proxy.stop()
        srv.shutdown()
        srv.server_close()
