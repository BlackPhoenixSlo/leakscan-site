"""Regression tests (NBR BUG): no spurious SSE ping storms and no idle landing /api/state poll loop."""
import os
import shutil
import subprocess
import sys
import threading
import time

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def test_wait_after_state_ignores_spurious_status_and_unchanged_report_notifies():
    """Fails on main: unchanged set_report/set_status wake wait_after_state early, causing : ping storms."""
    L = _load_ultra()
    hub = L.Hub()
    rep = {
        "likely": 10, "possible": 0, "total": 10, "pages": 2, "direct_media": 8,
        "domains": [{"domain": "site01.example", "n": 10, "likely": 10}],
        "by_domain": {}, "aliases": ["janedoee"], "phase": "done",
        "cse_sites": [], "top_leaks": [], "google_total": 0, "handle": "janedoee",
        "n_hosting": 1, "n_sites": 1, "quote": 250, "mega": [],
    }
    hub.set_report(rep, [])
    hub.set_status("10 likely")
    seq0, ver0 = hub.seq, hub._ver

    stop = threading.Event()

    def chatter():
        while not stop.is_set():
            hub.set_report(rep, [])
            hub.set_status("10 likely")
            time.sleep(0.03)

    t = threading.Thread(target=chatter, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        new, cur_seq, cur_ver, done = hub.wait_after_state(seq0, ver0, timeout=0.35)
        dt = time.monotonic() - t0
    finally:
        stop.set()
        t.join(timeout=1)

    assert new == [] and cur_seq == seq0 and cur_ver == ver0 and not done
    assert dt >= 0.30, f"wait_after_state woke early after {dt:.3f}s on unchanged notifies (ping storm)"


def test_scan_wait_after_ignores_status_only_notifies():
    """Fails on main: ScanJob._set(status=...) wakes wait_after with no new lines, emitting spurious pings."""
    L = _load_ultra()
    scan = L.ScanJob()
    scan.running = True
    scan._log("line 1")
    seq0 = scan.seq

    stop = threading.Event()

    def chatter():
        while not stop.is_set():
            scan._set(status="scanning")
            time.sleep(0.03)

    t = threading.Thread(target=chatter, daemon=True)
    t.start()
    try:
        t0 = time.monotonic()
        new, cur_seq, running = scan.wait_after(seq0, timeout=0.35)
        dt = time.monotonic() - t0
    finally:
        stop.set()
        t.join(timeout=1)

    assert new == [] and cur_seq == seq0 and running
    assert dt >= 0.30, f"ScanJob.wait_after woke early after {dt:.3f}s on status-only notify"


def test_idle_landing_skips_state_poll_while_sse_open():
    """Fails on main: landing / (PHASE='idle', !JOB, SSE open) polls /api/state every 5s forever."""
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
    className: '', dataset: {}, attrs: {}, style: {}, children: [], open: false, hidden: false,
    _html: '', _text: '',
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    appendChild(c) { this.children.push(c); return c; },
    insertBefore(c) { this.children.unshift(c); return c; },
    insertAdjacentHTML() {}, removeChild() {}, remove() {}, addEventListener() {}, closest() { return null; },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    querySelector(sel) { return sel === '.fill' ? (this._fill || (this._fill = { style: {} })) : null; }, querySelectorAll() { return []; },
    get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
  };
}
const byId = {};
const intervals = [], fetches = [];
let esInst = null;
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  setTimeout: () => 0, clearTimeout: () => {},
  setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; },
  clearInterval: () => {}, addEventListener: () => {},
  fetch: u => { fetches.push(String(u)); return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }); },
  EventSource: function() { esInst = this; this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: {
    getElementById: id => byId[id] || (byId[id] = makeEl('div')),
    createElement: tag => makeEl(tag),
    createDocumentFragment: () => makeEl('frag'),
    addEventListener: () => {}, querySelectorAll: () => [], body: makeEl('body'),
  },
};
ctx.window = ctx;
vm.runInNewContext(m[1], ctx);

const statePoll = intervals.find(x => x.ms === 5000);
if (!statePoll) { console.error('5s poll not found'); process.exit(1); }
const emptyRep = { total: 0, likely: 0, possible: 0, pages: 0, direct_media: 0, domains: [], aliases: [], phase: 'idle', cse_sites: [], top_leaks: [], google_total: 0, handle: '', quote: 0 };
ctx.setStatus({ scan: { running: false, lines: [] }, report: emptyRep, asset_counts: {}, status: 'idle', mode: 'report', seq: 0 });
fetches.length = 0;

// SSE open on idle landing -> 0 /api/state polls
for (let i = 0; i < 5; i++) statePoll.fn();
const idleHits = fetches.filter(u => u.startsWith('/api/state')).length;
if (idleHits !== 0) {
  console.error('Idle landing fired /api/state polls with open SSE:', idleHits);
  process.exit(1);
}

// If SSE drops (readyState !== 1), fallback poll still fires
esInst.readyState = 0;
statePoll.fn();
if (fetches.filter(u => u.startsWith('/api/state')).length !== 1) {
  console.error('Fallback /api/state poll did not fire when SSE disconnected');
  process.exit(1);
}
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
