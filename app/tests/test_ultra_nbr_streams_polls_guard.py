"""Guard tests (NBR): gzipped/lean /api/scan/stream, lean SSE batches, and cached ETag/304 JSON polls."""
import gzip
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zlib

import pytest

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def _setup_demo_root(tmp_path):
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
    return root


def _start_ultra(root):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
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


def test_json_polls_and_endpoints_return_etag_and_304(tmp_path):
    """Fails on base: /api/sessions, /api/state, /api/assets, /api/replay-media, /api/domain-links send no ETag/304."""
    root = _setup_demo_root(tmp_path)
    proc, _port, base = _start_ultra(root)
    try:
        for path in (
            "/api/sessions",
            "/api/state?job=demoReport01",
            "/api/state?job=demoReport01&slim=1",
            "/api/assets?job=demoReport01",
            "/api/replay-media?job=demoReport01",
            "/api/domain-links?job=demoReport01&d=leaks-a.example",
        ):
            req = urllib.request.Request(base + path, headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=5) as r:
                assert r.status == 200
                etag = r.headers.get("ETag")
                assert etag, f"{path} missing ETag"
                cc = r.headers.get("Cache-Control") or ""
                assert "no-cache" in cc, f"{path} should send Cache-Control: no-cache (got {cc!r})"
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                json.loads(raw)

            req304 = urllib.request.Request(base + path, headers={"Accept-Encoding": "gzip", "If-None-Match": etag})
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req304, timeout=5)
            assert exc.value.code == 304, f"{path} did not return 304 on matching ETag"
    finally:
        proc.kill()
        proc.wait()


def test_scan_sse_gzips_and_omits_duplicate_lines_history(tmp_path):
    """Fails on base: /api/scan/stream is uncompressed and resends 120 lines inside scan on every lines/end event."""
    root = _setup_demo_root(tmp_path)
    script = r"""
import json, select, socket, threading, time, zlib
import live_stream_site as L

sess = L.LiveSession("scanTest0001", handle="janedoee")
sess.auto = False
sess.scan.running = True
sess.scan.status = "phase 1/2"
sess.scan.cmd = "python3 pipeline_steps.py --name janedoee --very-long-cmd " + ("x" * 300)
for i in range(80):
    sess.scan._log(f"[scan] FOUND site{i:02d}.example — detail " + ("a" * 60))
with L.SESSIONS_LOCK:
    L.SESSIONS["scanTest0001"] = sess

srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

def producer():
    time.sleep(0.15)
    for k in range(5):
        sess.scan._log(f"[crawl] [10 / 20] extra line {k}")
        time.sleep(0.02)
    time.sleep(0.2)
    with sess.scan.cv:
        sess.scan.rc = 0
        sess.scan.status = "complete"
        sess.scan.running = False
        sess.scan.cv.notify_all()

threading.Thread(target=producer, daemon=True).start()

s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
try:
    s.sendall(
        b"GET /api/scan/stream?job=scanTest0001 HTTP/1.1\r\n"
        b"Host: 127.0.0.1\r\nAccept-Encoding: gzip\r\nConnection: close\r\n\r\n"
    )
    raw = b""
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        rdy, _, _ = select.select([s], [], [], 0.2)
        if not rdy:
            continue
        c = s.recv(65536)
        if not c:
            break
        raw += c
finally:
    s.close()
    srv.shutdown()

hdr, body = raw.split(b"\r\n\r\n", 1)
assert b"content-encoding: gzip" in hdr.lower(), f"/api/scan/stream not gzipped: {hdr!r}"
decoded = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body).decode("utf-8")
frames = [f for f in decoded.split("\n\n") if f.strip() and not f.strip().startswith(":")]
by_ev = {}
for fr in frames:
    ev = ""
    data = ""
    for ln in fr.splitlines():
        if ln.startswith("event:"):
            ev = ln[6:].strip()
        elif ln.startswith("data:"):
            data += ln[5:].strip()
    by_ev.setdefault(ev, []).append(json.loads(data))

assert "snapshot" in by_ev and len(by_ev["snapshot"][0]["lines"]) == 80
assert "lines" in by_ev and len(by_ev["lines"]) >= 1
for ev_obj in by_ev["lines"]:
    assert "lines" not in ev_obj["scan"], f"duplicate scan.lines resent on lines event: {ev_obj['scan'].keys()}"
    assert "cmd" not in ev_obj["scan"], "unchanged cmd resent on lines event"
assert "end" in by_ev
assert "lines" not in by_ev["end"][0], "duplicate scan.lines resent on end event"
assert len(body) < 3000, f"compressed /api/scan/stream unexpectedly large: {len(body)} bytes"
"""
    r = subprocess.run(
        [sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=20,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "0"},
    )
    assert r.returncode == 0, r.stderr or r.stdout


def test_slim_snapshot_drops_duplicate_domains_recent_and_scan_lines():
    """Fails on base: Hub.snapshot() always dumps duplicate domains, recent, elapsed, and 120 scan.lines."""
    L = _load_ultra()
    hub = L.Hub()
    scan = L.ScanJob()
    scan.running = True
    scan.status = "crawling"
    scan._log("=== [crawl] Deep crawl ===")
    for i in range(60):
        scan._log(f"[{i + 1} / 100] site{i:02d}.example")
    domains = [{"domain": f"site{i:02d}.example", "n": 100 - i, "likely": 100 - i} for i in range(60)]
    hub.set_report({
        "likely": 4000, "possible": 0, "total": 4000, "pages": 100, "direct_media": 3900,
        "domains": domains, "by_domain": {}, "aliases": ["janedoee"], "phase": "done",
        "cse_sites": [], "top_leaks": [], "google_total": 0, "handle": "janedoee",
        "n_hosting": 60, "n_sites": 60, "quote": 500, "mega": [],
    }, [{"domain": "site01.example", "url": "https://site01.example/a.jpg", "kind": "image", "bucket": "LIKELY"}])

    slim = hub.snapshot(scan=scan, prefix="webscans/x", slug="abc12345", slim=True)
    assert "domains" not in slim, "slim snapshot must omit duplicate top-level domains"
    assert "elapsed" not in slim and "domain_count" not in slim
    assert "recent" not in slim, "done slim snapshot must omit unread recent[]"
    assert "lines" not in slim["scan"], "slim snapshot must omit 120-line scan.lines"
    assert slim["scan"]["step_idx"] == 3
    assert slim["scan"]["prog"] == [60, 100]

    batch = hub.snapshot(scan=scan, prefix="webscans/x", slug="abc12345", slim=True, for_batch=True, include_cmd=False)
    for k in ("dm", "chat_enabled", "scan_enabled", "prefix", "slug", "domains", "recent"):
        assert k not in batch, f"batch snapshot must omit static/unread field {k}"
    assert "cmd" not in batch["scan"]

    # Default non-slim snapshot preserves full /api/state contract (including scan.lines for bench_ultra_scan.py)
    full = hub.snapshot(scan=scan, prefix="webscans/x", slug="abc12345")
    assert "lines" in full["scan"] and len(full["scan"]["lines"]) == 61
    assert "domains" in full and "prefix" in full


def test_state_cache_never_answers_with_an_older_report(tmp_path):
    """Fails when cache keys use id(report): a freed report's id is reused by the next one."""
    root = _setup_demo_root(tmp_path)
    script = r"""
import json, threading, urllib.request
import live_stream_site as L

sess = L.LiveSession("staleTest001", handle="janedoee")
sess.auto = False
sess.ensure_producer = lambda: None
L.SESSIONS["staleTest001"] = sess
srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

def get(p):
    return urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}{p}", timeout=5).read().decode()

stale = 0
for i in range(200):
    for j in range(3):
        url = f"https://a.example/m/{i}-{j}.jpg"
        sess.hub.set_report({
            "likely": 1, "possible": 0, "total": 1, "pages": 0, "direct_media": 1, "phase": "scanning",
            "domains": [{"domain": "a.example", "n": 1, "likely": 1}], "aliases": ["janedoee"],
            "by_domain": {"a.example": [{"url": url, "kind": "image", "bucket": "LIKELY"}]},
        }, [])
    for p in ("/api/state?slim=1&", "/api/replay-media?", "/api/domain-links?d=a.example&"):
        stale += url not in get(p + "job=staleTest001")
assert stale == 0, f"{stale} of 600 answers came from an older report"
"""
    r = subprocess.run(
        [sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=30,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "0"},
    )
    assert r.returncode == 0, r.stderr or r.stdout


def test_lobby_polls_every_4s_when_visible_and_pauses_when_hidden():
    """Visible idle lobby polls /api/sessions on every 4s tick (for ~4s scan discovery via 304); hidden tab skips."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);
const byId = {};
const mk = () => ({ style: {}, dataset: {}, hidden: false, innerHTML: '', textContent: '', children: [],
  classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
  addEventListener(){}, querySelector(){ return null; }, querySelectorAll(){ return []; }, appendChild(){} });
let calls = 0;
const intervals = [];
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s }, performance: { now: () => 0 },
  requestAnimationFrame: () => 0, setTimeout: () => 0, clearTimeout: () => {}, clearInterval: () => {},
  setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; },
  addEventListener: () => {},
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  fetch: (u) => { if (String(u).startsWith('/api/sessions')) calls++; return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve('[]'), json: () => Promise.resolve([]) }); },
  location: { pathname: '/', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: { hidden: false, body: mk(), getElementById: id => byId[id] || (byId[id] = mk()), createElement: mk, addEventListener: () => {}, querySelectorAll: () => [] },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);
const poll = intervals.find(x => x.ms === 4000);
if (!poll) { console.error('4000ms lobby poll missing'); process.exit(1); }
const initCalls = calls;
poll.fn(); poll.fn(); poll.fn();
if (calls !== initCalls + 3) { console.error('visible lobby skipped ticks:', calls - initCalls); process.exit(1); }
ctx.document.hidden = true;
poll.fn(); poll.fn();
if (calls !== initCalls + 3) { console.error('hidden lobby did not pause:', calls - initCalls); process.exit(1); }
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
