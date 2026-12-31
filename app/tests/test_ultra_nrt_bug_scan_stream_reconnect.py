"""Regression tests (NRT BUG): /api/scan/stream resumes via Last-Event-ID and never duplicates console lines."""
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import time
import zlib

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def test_scan_stream_resumes_via_last_event_id_and_handles_restart(tmp_path):
    """Fails on base: /api/scan/stream emits no id: and resends full snapshot on reconnect."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    script = r"""
import json, select, socket, threading, time, zlib
import live_stream_site as L

sess = L.LiveSession("scanRec00001", handle="janedoee")
sess.auto = False
sess.scan.running = True
sess.scan.status = "phase 1/2"
sess.scan.cmd = "python3 pipeline_steps.py --name janedoee"
for i in range(20):
    sess.scan._log(f"[scan] line {i}")
with L.SESSIONS_LOCK:
    L.SESSIONS["scanRec00001"] = sess

srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

def read_sse(headers_extra="", stop_ev="lines", min_count=1, job="scanRec00001"):
    s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
    try:
        s.sendall((
            f"GET /api/scan/stream?job={job} HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\nAccept-Encoding: gzip\r\n"
            + headers_extra + "Connection: close\r\n\r\n"
        ).encode("latin1"))
        raw = b""
        hdr = None
        decomp = None
        sse_buf = ""
        frames = []
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            rdy, _, _ = select.select([s], [], [], 0.15)
            if not rdy:
                continue
            c = s.recv(65536)
            if not c:
                break
            raw += c
            if hdr is None and b"\r\n\r\n" in raw:
                hdr, body = raw.split(b"\r\n\r\n", 1)
                if b"content-encoding: gzip" in hdr.lower():
                    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                raw = body
            if hdr is not None and raw:
                chunk = decomp.decompress(raw) if decomp else raw
                raw = b""
                sse_buf += chunk.decode("utf-8", "replace")
                while "\n\n" in sse_buf:
                    fr, sse_buf = sse_buf.split("\n\n", 1)
                    if not fr.strip() or fr.strip().startswith(":"):
                        continue
                    ev = {"id": "", "event": "", "data": ""}
                    for ln in fr.splitlines():
                        if ln.startswith("id:"):
                            ev["id"] = ln[3:].strip()
                        elif ln.startswith("event:"):
                            ev["event"] = ln[6:].strip()
                        elif ln.startswith("data:"):
                            ev["data"] += ln[5:].strip()
                    frames.append(ev)
                if sum(1 for f in frames if f["event"] == stop_ev) >= min_count:
                    break
        return frames
    finally:
        s.close()

# 1. Initial connect gets snapshot with non-empty id:
f1 = read_sse(stop_ev="snapshot", min_count=1)
assert len(f1) >= 1 and f1[0]["event"] == "snapshot", f1
last_id = f1[0]["id"]
assert last_id, f"snapshot missing id: line: {f1[0]}"
snap_data = json.loads(f1[0]["data"])
assert len(snap_data["lines"]) == 20

# 2. Emit 5 lines while client is disconnected, then reconnect with Last-Event-ID
for i in range(20, 25):
    sess.scan._log(f"[crawl] line {i}")

f2 = read_sse(headers_extra=f"Last-Event-ID: {last_id}\r\n", stop_ev="lines", min_count=1)
events2 = [f["event"] for f in f2]
assert "snapshot" not in events2, f"reconnect resent full snapshot: {events2}"
lines2 = [ln for f in f2 if f["event"] == "lines" for ln in json.loads(f["data"])["lines"]]
assert lines2 == [f"[crawl] line {i}" for i in range(20, 25)], f"wrong resumed lines: {lines2}"
assert f2[-1]["id"] and f2[-1]["id"] != last_id

# 3. Wrong boot id (simulating server restart) must resend full snapshot
f3 = read_sse(headers_extra="Last-Event-ID: deadbeef:20\r\n", stop_ev="snapshot", min_count=1)
assert f3 and f3[0]["event"] == "snapshot", f"restart boot_id did not resend snapshot: {f3}"
assert len(json.loads(f3[0]["data"])["lines"]) == 25

# 4. More lines than the ring holds while disconnected: all 800 it still has, never a cut to the last 120
f4 = read_sse(stop_ev="snapshot")
for i in range(1000):
    sess.scan._log(f"[crawl] far {i}")
f5 = read_sse(headers_extra=f"Last-Event-ID: {f4[0]['id']}\r\n")
assert [f["event"] for f in f5] == ["lines"], [f["event"] for f in f5]
assert json.loads(f5[0]["data"])["lines"] == [f"[crawl] far {i}" for i in range(200, 1000)]

# 5. Status and command that changed while disconnected arrive without waiting for a new line
sess.scan._set(status="phase 2/2", cmd="cmd two")
f6 = read_sse(headers_extra=f"Last-Event-ID: {f5[0]['id']}\r\n")
assert f6 and json.loads(f6[0]["data"])["lines"] == [], f6
meta = json.loads(f6[0]["data"])["scan"]
assert (meta["status"], meta["cmd"]) == ("phase 2/2", "cmd two"), meta

# 6. An id from another scan, or a malformed one, gets the snapshot
other = L.LiveSession("scanRec00002", handle="janedoee")
other.auto = False
other.scan.running = True
other.scan._log("other")
with L.SESSIONS_LOCK:
    L.SESSIONS["scanRec00002"] = other
own = f4[0]["id"].split(":")[0]
foreign = read_sse(stop_ev="snapshot", job="scanRec00002")[0]["id"]
for bad in (foreign, own + ":\u00b2", own + ":" + "1" * 5000, own + ":-1", own + ":999999", "x"):
    f7 = read_sse(headers_extra=f"Last-Event-ID: {bad}\r\n", stop_ev="snapshot")
    assert f7 and f7[0]["event"] == "snapshot", (bad[:40], f7)

# 7. Rescanning the same slug rotates run_id so an old Last-Event-ID from run 1 gets full snapshot
sess.scan._run = lambda *a, **kw: None
sess.scan.running = False
assert sess.scan.start("janedoee", ["janedoee"], "webscans/rescan_guard")
assert sess.scan.run_id != own, "ScanJob.start() did not rotate run_id"
for i in range(60):
    sess.scan._log(f"[rescan] line {i}")
f8 = read_sse(headers_extra=f"Last-Event-ID: {own}:30\r\n", stop_ev="snapshot")
assert f8 and f8[0]["event"] == "snapshot", f"rescan reused run_id: {f8}"
assert len(json.loads(f8[0]["data"])["lines"]) == 60

srv.shutdown()
"""
    r = subprocess.run(
        [sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=20,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "0"},
    )
    assert r.returncode == 0, r.stderr or r.stdout


def test_client_scanlog_replaces_on_snapshot_never_duplicates():
    """Fails on base: streamScan() appends snapshot lines onto existing #scanlog, duplicating history."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

function makeEl(tag) {
  return {
    tagName: (tag || 'div').toUpperCase(),
    dataset: {}, attrs: {}, style: {}, children: [], hidden: false,
    scrollTop: 0, _t: '',
    get textContent() { return this._t; }, set textContent(v) { this._t = String(v); },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] || null; },
    addEventListener() {}, appendChild(c) { this.children.push(c); return c; },
    classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
}
const byId = {};
const esList = [];
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s }, performance: { now: () => 0 },
  requestAnimationFrame: () => 0, setTimeout: () => 0, clearTimeout: () => {},
  setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }),
  EventSource: function(u) {
    this.url = u; this.ls = {}; this.readyState = 1;
    this.addEventListener = (t, f) => { (this.ls[t] = this.ls[t] || []).push(f); };
    this.fire = (t, data) => { (this.ls[t] || []).forEach(f => f({ data: JSON.stringify(data) })); };
    this.close = () => {};
    esList.push(this);
  },
  location: { pathname: '/s/scanRec00001', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: {
    hidden: false, body: makeEl('body'),
    getElementById: id => byId[id] || (byId[id] = makeEl('div')),
    createElement: makeEl, createDocumentFragment: () => makeEl('f'),
    addEventListener: () => {}, querySelectorAll: () => [],
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

ctx.streamScan();
const se = esList.find(x => String(x.url).includes('/api/scan/stream'));
if (!se) { console.error('scan EventSource not created'); process.exit(1); }

se.fire('snapshot', { lines: ['L1', 'L2', 'L3'], status: 'running', cmd: '' });
se.fire('lines', { lines: ['L4', 'L5'], scan: { status: 'running' } });
// Simulate reconnect fallback delivering a full snapshot with all 5 lines
se.fire('snapshot', { lines: ['L1', 'L2', 'L3', 'L4', 'L5'], status: 'running', cmd: '' });
const got = byId.scanlog.textContent.split('\n').filter(Boolean);
if (got.length !== 5 || got.join(',') !== 'L1,L2,L3,L4,L5') {
  console.error('scanlog duplicated lines after snapshot:', got);
  process.exit(1);
}
// A restarted server has no console lines: keep what the viewer already has
se.fire('snapshot', { lines: [], status: 'idle', cmd: '' });
if (byId.scanlog.textContent !== 'L1\nL2\nL3\nL4\nL5\n') {
  console.error('console wiped by an empty snapshot:', byId.scanlog.textContent);
  process.exit(1);
}
// A new scan with non-empty lines still replaces the old console
se.fire('snapshot', { lines: ['NEW1', 'NEW2'], status: 'running', cmd: '' });
if (byId.scanlog.textContent !== 'NEW1\nNEW2\n') {
  console.error('new scan snapshot did not replace console:', byId.scanlog.textContent);
  process.exit(1);
}
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
