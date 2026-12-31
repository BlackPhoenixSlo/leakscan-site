"""Guard tests (NRT): 0 polls, 0 idle timers, bounded replay settle, and 0 idle producer rebuilds on finished reports."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def test_finished_report_zero_polls_and_clears_idle_interval():
    """Fails on base: already-finished report fires 2 /api/state polls (including while hidden) and never clears the 5s interval."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

function makeEl(tag) {
  const cls = new Set();
  return {
    tagName: (tag || 'div').toUpperCase(),
    dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false,
    _html: '', _text: '',
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] || null; },
    appendChild(c) { this.children.push(c); return c; }, insertBefore(c) { this.children.unshift(c); return c; },
    insertAdjacentHTML() {}, removeChild() {}, remove() {}, addEventListener() {}, closest() { return null; },
    classList: { add(...a){a.forEach(x=>cls.add(x));}, remove(...a){a.forEach(x=>cls.delete(x));}, toggle(){}, contains(x){return cls.has(x);} },
    querySelector(sel) { return sel === '.fill' ? (this._fill || (this._fill = { style: {} })) : null; },
    querySelectorAll() { return []; },
    get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
    get childElementCount() { return this.children.length; },
  };
}
const byId = {};
const intervals = [], cleared = [], fetches = [];
let esInst = null;
const initSnap = {
  seq: 20, _ver: 2, total: 100, pages: 20, mode: 'report', status: '100 likely', done: false,
  asset_counts: { gallery: 0, cse: 0, grids: 0, linkcards: 0, gimages: 0 },
  report: {
    total: 100, likely: 100, possible: 0, pages: 20, direct_media: 80,
    domains: [{ domain: 'site01.example', n: 100 }], aliases: ['janedoee'],
    phase: 'done', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
  },
  by_domain: { 'site01.example': [{ url: 'https://site01.example/m/0.jpg', kind: 'image', bucket: 'LIKELY' }] },
  scan: { running: false, status: 'idle', handle: 'janedoee', prefix: '', seq: 0, rc: null, cmd: '', phase: '' },
  dm: {}, chat_enabled: false, scan_enabled: false, prefix: 'webscans/x', slug: 'whaleRep0001',
};
byId.__init = makeEl('script');
byId.__init.textContent = JSON.stringify(initSnap);

const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  performance: { now: () => 0 }, requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
  setTimeout: () => 0, clearTimeout: () => {},
  setInterval: (fn, ms) => { const id = intervals.length + 1; intervals.push({ id, fn, ms }); return id; },
  clearInterval: id => { cleared.push(id); },
  addEventListener: () => {},
  fetch: u => { fetches.push(String(u)); return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(initSnap) }); },
  EventSource: function() { esInst = this; this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/s/whaleRep0001', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: {
    hidden: false, body: makeEl('body'),
    getElementById: id => byId[id] || (id.startsWith('__') ? null : (byId[id] = makeEl('div'))),
    createElement: makeEl, createDocumentFragment: () => makeEl('f'),
    addEventListener: () => {}, querySelectorAll: () => [],
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

const poll = intervals.find(x => x.ms === 5000);
if (!poll) { console.error('5s poll not registered'); process.exit(1); }
fetches.length = 0;

// On an already-finished report with open SSE: 0 /api/state polls AND interval cleared
poll.fn();
poll.fn();
if (fetches.filter(u => u.startsWith('/api/state')).length !== 0) {
  console.error('finished report polled /api/state while idle with open SSE:', fetches);
  process.exit(1);
}
if (!cleared.includes(poll.id)) {
  console.error('5s poll interval was not cleared when finished report settled');
  process.exit(1);
}

// Re-armed when SSE errors, pauses while hidden, resumes when visible
esInst.readyState = 0;
esInst.onerror();
const activeAfterErr = intervals.filter(x => x.ms === 5000 && !cleared.includes(x.id));
if (activeAfterErr.length < 1) {
  console.error('5s fallback poll not re-armed on SSE error');
  process.exit(1);
}
ctx.document.hidden = true;
activeAfterErr[activeAfterErr.length - 1].fn();
if (fetches.filter(u => u.startsWith('/api/state')).length !== 0) {
  console.error('hidden finished report fired /api/state poll');
  process.exit(1);
}
ctx.document.hidden = false;
activeAfterErr[activeAfterErr.length - 1].fn();
if (fetches.filter(u => u.startsWith('/api/state')).length !== 1) {
  console.error('visible finished report did not poll fallback when SSE disconnected');
  process.exit(1);
}
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout


@pytest.mark.parametrize("fail_pct", [0, 80])
def test_finished_report_replay_settles_without_hammering_or_losing_images(fail_pct):
    """Base replays 2,000 tiles for ~90 s. It must stop after one pass, load at most ~22 images/s (each one reaches a leak
    site), and fall back on the rest of the pool when images fail."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

function makeEl(tag) {
  const cls = new Set();
  return {
    tagName: (tag || 'div').toUpperCase(),
    dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false,
    _html: '', _text: '',
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] || null; },
    appendChild(c) { this.children.push(c); return c; }, insertBefore(c) { this.children.unshift(c); return c; },
    replaceChild(n, o) { const i = this.children.indexOf(o); if (i >= 0) this.children[i] = n; return o; },
    insertAdjacentHTML() {}, removeChild() {}, remove() {}, addEventListener() {}, closest() { return null; },
    classList: { add(...a){a.forEach(x=>cls.add(x));}, remove(...a){a.forEach(x=>cls.delete(x));}, toggle(){}, contains(x){return cls.has(x);} },
    querySelector() { return null; },
    querySelectorAll(sel) { return sel === '.wtile' ? this.children.filter(c => c.classList.contains('wtile')) : []; },
    get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
  };
}
const byId = {};
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  performance: { now: () => 0 }, requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }),
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/s/whaleRep0001', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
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

const total = +process.argv[2], failPct = +process.argv[3], imgs = [];
for (let p = 0; imgs.length < total; p++)
  for (let h = 1; h <= 60 && imgs.length < total; h++)
    for (let k = 0; k < 12 && imgs.length < total; k++)
      imgs.push([`site${h}.example`, `https://site${h}.example/m/${p}_${k}.jpg`]);
let now = 0, seq = 0, timers = [], loads = [], ok = 0, tiles = 0;
ctx.setTimeout = (fn, ms) => { timers.push({ at: now + (ms || 0), id: ++seq, fn }); return seq; };
ctx.Image = class { getAttribute() { return this._s; } set src(u) {
  this._s = u; loads.push(now); const n = loads.length;
  timers.push({ at: now + 30, id: ++seq, fn: () => { if ((n * 37) % 100 < failPct) this.onerror(); else { ok++; this.onload(); } } });
} };
ctx.setPhase('done');
const perHost = {}, strip = ctx.document.getElementById('siteshotgrids');
strip.querySelectorAll = () => Object.keys(perHost).filter(h => perHost[h] >= 5).slice(0, 18).map(h => ({ getAttribute: () => h }));
ctx.addWallImg = ev => { tiles++; perHost[ev.domain] = (perHost[ev.domain] || 0) + 1; };
ctx.addWallTile = () => { tiles++; };
vm.runInContext(`_assetsReady=true; _replayKey=JOB; _replayMedia=${JSON.stringify(imgs)};`, ctx);
ctx.maybeReplay();
while (timers.length && now < 200000) { timers.sort((a, b) => a.at - b.at || a.id - b.id); const t = timers.shift(); now = t.at; t.fn(); }
let peak = 0;
loads.forEach((t, i) => { peak = Math.max(peak, loads.slice(i).filter(x => x < t + 1000).length); });
console.log(JSON.stringify({ loads: loads.length, ok, tiles, peak, settled: now, left: vm.runInContext('_wallQ.length', ctx) }));
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py"), "2000", str(fail_pct)],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
    out = json.loads(r.stdout)
    assert out["left"] == 0 and out["peak"] <= 24, out
    if fail_pct:
        assert out["ok"] >= 216, out
    else:
        assert 216 <= out["loads"] <= 260 and out["tiles"] <= 296 and out["settled"] < 20000, out


def test_producer_session_skips_unchanged_idle_rebuilds_and_caches_mega(tmp_path, monkeypatch):
    """Fails on base: producer_session calls build_report_live + mega_packs.load on every idle tick."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    (root / "exports" / "webscans" / "webscan_p_latest").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))

    (root / "webscans" / "webscan_p.crawl.json").write_text(
        json.dumps([{"domain": "site01.example", "media": ["https://site01.example/m/janedoee-1.jpg"], "pages": []}]),
        encoding="utf-8",
    )
    (root / "exports" / "webscans" / "webscan_p_latest" / "metadata.jsonl").write_text(
        json.dumps({"url": "https://site01.example/m/janedoee-1.jpg", "domain": "site01.example", "bucket": "LIKELY"}) + "\n",
        encoding="utf-8",
    )
    mega_p = root / "webscans" / "webscan_p.mega.json"
    mega_p.write_text("[]", encoding="utf-8")

    sess = L.LiveSession("idleProd0001", handle="janedoee", aliases=["janedoee"], prefix="webscans/webscan_p", readonly=True)
    sess.viewers = 1
    L._hydrate_session(sess)

    calls = {"build": 0, "mega_load": 0}
    orig_build = L.build_report_live
    orig_mega_load = L.mega_packs.load

    def count_build(*a, **kw):
        calls["build"] += 1
        return orig_build(*a, **kw)

    def count_mega(p):
        calls["mega_load"] += 1
        return orig_mega_load(p)

    monkeypatch.setattr(L, "build_report_live", count_build)
    monkeypatch.setattr(L.mega_packs, "load", count_mega)

    t = threading.Thread(target=L.producer_session, args=(sess, 0.02), daemon=True)
    t.start()
    try:
        time.sleep(0.25)
        b_idle = calls["build"]
        m_idle = calls["mega_load"]
        assert b_idle <= 1, f"producer_session rebuilt unchanged finished report {b_idle} times during idle"
        assert m_idle <= 1, f"mega_packs.load re-read unchanged disk {m_idle} times during idle"

        # Writing a new mega pack on disk must wake producer_session and publish it!
        pack = [{"url": "https://leakshaven.example/?id=new1", "title": "janedoee pack",
                 "size": 500_000_000, "videos": 1, "images": 2, "posted": "2026-12-01", "site": "leakshaven.example"}]
        mega_p.write_text(json.dumps(pack), encoding="utf-8")
        st = os.stat(mega_p)
        os.utime(mega_p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(sess.hub.report.get("mega") or []) == 0:
            time.sleep(0.02)
        assert len(sess.hub.report.get("mega") or []) == 1, "producer_session missed new .mega.json on disk"
    finally:
        sess.viewers = 0
        t.join(timeout=2)


def test_sessions_panel_notices_new_scan_while_idle_and_on_unhide():
    """Bare landing / and finished --prefix / clear /api/state poll yet still notice new scans in #sessionssec (and pause while hidden)."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

function makeEl(tag) {
  const cls = new Set();
  return {
    tagName: (tag || 'div').toUpperCase(),
    dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false,
    _html: '', _text: '',
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] || null; },
    appendChild(c) { this.children.push(c); return c; }, insertBefore(c) { this.children.unshift(c); return c; },
    insertAdjacentHTML() {}, removeChild() {}, remove() {}, addEventListener() {}, closest() { return null; },
    classList: { add(...a){a.forEach(x=>cls.add(x));}, remove(...a){a.forEach(x=>cls.delete(x));}, toggle(){}, contains(x){return cls.has(x);} },
    querySelector() { return null; }, querySelectorAll() { return []; },
    get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
    get childElementCount() { return this.children.length; },
  };
}

async function runCase(phase) {
  const byId = {};
  const intervals = [], cleared = [], fetches = [], visHandlers = [];
  let sessionsPayload = [{ slug: 'oldSlug0001', handle: 'janedoee', state: 'done', total: 14, viewers: 0, created: 100 }];
  const initSnap = {
    seq: phase === 'done' ? 14 : 0, _ver: 1, total: phase === 'done' ? 14 : 0, pages: 0, mode: 'report',
    status: phase === 'done' ? '14 likely' : 'no scan yet', done: false,
    asset_counts: { gallery: 0, cse: 0, grids: 0, linkcards: 0, gimages: 0 },
    report: {
      total: phase === 'done' ? 14 : 0, likely: phase === 'done' ? 14 : 0, possible: 0, pages: 0, direct_media: 0,
      domains: phase === 'done' ? [{ domain: 'site01.example', n: 14, s: 1 }] : [],
      aliases: phase === 'done' ? ['janedoee'] : [], phase, cse_sites: [], top_leaks: [], google_total: 0,
      handle: phase === 'done' ? 'janedoee' : '', quote: 0,
    },
    by_domain: {}, scan: { running: false, status: 'idle', handle: '', prefix: '', seq: 0, rc: null, cmd: '', phase: '' },
    dm: {}, chat_enabled: false, scan_enabled: true, prefix: phase === 'done' ? 'webscans/webscan_demo' : '', slug: '',
  };
  byId.__init = makeEl('script');
  byId.__init.textContent = JSON.stringify(initSnap);

  const ctx = {
    URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
    encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
    performance: { now: () => 0 }, requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
    setTimeout: () => 0, clearTimeout: () => {},
    setInterval: (fn, ms) => { const id = intervals.length + 1; intervals.push({ id, fn, ms }); return id; },
    clearInterval: id => { cleared.push(id); },
    addEventListener: () => {},
    fetch: u => {
      const s = String(u); fetches.push(s);
      if (s.includes('/api/sessions')) {
        const body = JSON.stringify(sessionsPayload);
        return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(body), json: () => Promise.resolve(sessionsPayload) });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(initSnap) });
    },
    EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
    location: { pathname: '/', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
    history: { pushState: () => {} },
    document: {
      hidden: false, body: makeEl('body'),
      getElementById: id => byId[id] || (id.startsWith('__') ? null : (byId[id] = makeEl('div'))),
      createElement: makeEl, createDocumentFragment: () => makeEl('f'),
      addEventListener: (t, fn) => { if (t === 'visibilitychange') visHandlers.push(fn); },
      querySelectorAll: () => [],
    },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(m[1], ctx);
  await new Promise(r => setImmediate(r));

  // 5s /api/state poll must be cleared on both idle landing and finished --prefix /
  const poll5 = intervals.find(x => x.ms === 5000);
  if (!poll5 || !cleared.includes(poll5.id)) {
    console.error(phase, '5s /api/state poll not cleared'); process.exit(1);
  }
  // 4s sessions poll must stay active
  const poll4 = intervals.find(x => x.ms === 4000);
  if (!poll4 || cleared.includes(poll4.id)) {
    console.error(phase, '4s loadSessions poll missing or cleared'); process.exit(1);
  }

  // While hidden, 4s loadSessions must NOT fetch /api/sessions
  fetches.length = 0;
  ctx.document.hidden = true;
  poll4.fn();
  await new Promise(r => setImmediate(r));
  if (fetches.some(u => u.includes('/api/sessions'))) {
    console.error(phase, 'hidden tab fetched /api/sessions:', fetches); process.exit(1);
  }

  // New scan of same creator starts while tab is hidden; un-hiding must immediately show it in #sesslist!
  sessionsPayload = [
    { slug: 'newScan0002', handle: 'janedoee', state: 'running', total: 5, viewers: 1, created: 200 },
    ...sessionsPayload,
  ];
  ctx.document.hidden = false;
  visHandlers.forEach(fn => fn());
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  if (!byId.sesslist.innerHTML.includes('newScan0002')) {
    console.error(phase, 'un-hidden sessions panel missed newScan0002:', byId.sesslist.innerHTML); process.exit(1);
  }
  if (fetches.some(u => u.includes('/api/state'))) {
    console.error(phase, 'unexpected /api/state poll:', fetches); process.exit(1);
  }
}

(async () => {
  await runCase('idle');
  await runCase('done');
})().catch(e => { console.error(e); process.exit(1); });
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout


def test_idle_finished_report_isolated_when_new_scan_of_same_creator_starts(tmp_path, monkeypatch):
    """Finished /s/<slug1> for janedoee stays idle (0 rebuilds, unchanged data) when /s/<slug2> scans janedoee."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))

    sess1 = L.LiveSession("sameCrOld001", handle="janedoee", aliases=["janedoee"], readonly=True)
    p1 = sess1.prefix
    (root / f"{p1}.crawl.json").write_text(
        json.dumps([{"domain": "site01.example", "media": ["https://site01.example/m/janedoee-old.jpg"], "pages": []}]),
        encoding="utf-8",
    )
    (root / "exports" / f"{p1}_latest").mkdir(parents=True)
    (root / "exports" / f"{p1}_latest" / "metadata.jsonl").write_text(
        json.dumps({"url": "https://site01.example/m/janedoee-old.jpg", "domain": "site01.example", "bucket": "LIKELY"}) + "\n",
        encoding="utf-8",
    )
    sess1.viewers = 1
    L._hydrate_session(sess1)
    assert sess1.hub.total == 1

    calls = {"build_s1": 0}
    orig_build = L.build_report_live

    def spy_build(assets_dir, prefix, scan):
        if prefix == p1:
            calls["build_s1"] += 1
        return orig_build(assets_dir, prefix, scan)

    monkeypatch.setattr(L, "build_report_live", spy_build)
    t = threading.Thread(target=L.producer_session, args=(sess1, 0.02), daemon=True)
    t.start()
    try:
        # Create a second session for the SAME creator janedoee and write its artifacts
        sess2 = L.LiveSession("sameCrNew002", handle="janedoee", aliases=["janedoee"])
        assert sess2.prefix != sess1.prefix
        p2 = sess2.prefix
        L._wipe_webscan_scratch(p2)
        (root / f"{p2}.crawl.json").write_text(
            json.dumps([{"domain": "site02.example", "media": [f"https://site02.example/m/janedoee-new-{i}.jpg" for i in range(10)], "pages": []}]),
            encoding="utf-8",
        )
        time.sleep(0.25)
        assert calls["build_s1"] == 0, f"finished janedoee report rebuilt {calls['build_s1']} times when new janedoee scan wrote artifacts"
        assert sess1.hub.total == 1
        assert [d["domain"] for d in sess1.hub.report["domains"]] == ["site01.example"]
        assert (root / f"{p1}.crawl.json").exists(), "wiping slug2 scratch deleted slug1 crawl"
    finally:
        sess1.viewers = 0
        t.join(timeout=2)


def _finished(L, root, slug, urls):
    sess = L.LiveSession(slug, handle="janedoee", aliases=["janedoee"], readonly=True)
    out = root / "exports" / f"{sess.prefix}_latest"
    out.mkdir(parents=True, exist_ok=True)
    (out / "metadata.jsonl").write_text("".join(
        json.dumps({"url": f"https://site01.example/m/{i}.jpg", "domain": "site01.example", "bucket": "LIKELY"}) + "\n"
        for i in range(urls)), encoding="utf-8")
    return sess


def _until(fn, s=3.0):
    end = time.monotonic() + s
    while not fn() and time.monotonic() < end:
        time.sleep(0.01)
    return fn()


def test_live_wall_gets_every_image_of_a_checkpoint_that_stays_unchanged(tmp_path, monkeypatch):
    """One pass sends 4 per site, so the producer must go on until a pass is empty, and never add those images to the total."""
    L = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    sess = L.LiveSession("wallDrain001", handle="janedoee", aliases=["janedoee"])
    (tmp_path / f"{sess.prefix}.crawl.json").write_text(json.dumps([
        {"domain": f"site{h:02d}.example", "pages": [],
         "media": [f"https://site{h:02d}.example/media/janedoee-h{h:02d}-m{m:04d}.jpg" for m in range(150)]}
        for h in range(3)]), encoding="utf-8")
    L._write_real_aliases(sess.prefix, ["janedoee"])
    sess.scan.running, sess.scan.handle, sess.scan.aliases, sess.scan.prefix = True, "janedoee", ["janedoee"], sess.prefix
    totals = set()
    t = threading.Thread(target=L.producer_session, args=(sess, 0.02), daemon=True)
    t.start()
    try:
        assert _until(lambda: totals.add(sess.hub.total) or sess.hub.seq >= 450), sess.hub.seq
        assert totals <= {0, 450}, totals
    finally:
        sess.scan.running = False
        t.join(timeout=2)


def test_a_failed_read_on_opening_is_retried(tmp_path, monkeypatch):
    L = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    sess = _finished(L, tmp_path, "failOnce0001", 5)
    gal = tmp_path / f"{sess.prefix}_gallery_imgs"
    gal.mkdir(parents=True)
    (gal / "site01-example.jpg").write_bytes(b"x")
    failed = set()

    def once(name):
        orig = getattr(L, name)

        def f(*a):
            if name not in failed:
                failed.add(name)
                raise OSError(24, "Too many open files")
            return orig(*a)
        monkeypatch.setattr(L, name, f)
    once("build_report_live")
    once("build_catalog")
    sess.viewers = 1
    L._hydrate_session(sess)
    assert failed == {"build_report_live", "build_catalog"}
    t = threading.Thread(target=L.producer_session, args=(sess, 0.02), daemon=True)
    t.start()
    try:
        assert _until(lambda: sess.hub.report["total"] == 5 and len(sess.hub.assets["gallery"]) == 1)
    finally:
        sess.viewers = 0
        t.join(timeout=2)


def test_a_restarted_producer_compares_with_what_the_hub_holds(tmp_path, monkeypatch):
    """A backup restored with its old time stamps is the file the report was first opened from, not the one on screen."""
    L = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    sess = _finished(L, tmp_path, "restore00001", 5)
    meta = tmp_path / "exports" / f"{sess.prefix}_latest" / "metadata.jsonl"
    old, st, dst = meta.read_bytes(), meta.stat(), meta.parent.stat()
    L._hydrate_session(sess)

    def watch(want):
        sess.viewers = 1
        t = threading.Thread(target=L.producer_session, args=(sess, 0.02), daemon=True)
        t.start()
        try:
            assert _until(lambda: sess.hub.report["total"] == want), sess.hub.report["total"]
        finally:
            sess.viewers = 0
            t.join(timeout=2)
    _finished(L, tmp_path, "restore00001", 9)
    watch(9)
    meta.write_bytes(old)
    os.utime(meta, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.utime(meta.parent, ns=(dst.st_atime_ns, dst.st_mtime_ns))
    watch(5)


def test_finished_report_replay_fills_missing_panels_from_rest_at_main_rate():
    """Fails on fix.patch alone: when 80% of images fail and early hosts consume the first 296 slots, _replayRest still holds
    unpaneled hosts; draining wanted items from _replayRest matches main's panel count at <= 23 req/s (<= 6/0.25s per host)."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);
function makeEl(tag) {
  const cls = new Set();
  return {
    tagName: (tag || 'div').toUpperCase(), dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false, _html: '', _text: '',
    get className() { return [...cls].join(' '); }, set className(v) { cls.clear(); String(v||'').split(/\s+/).filter(Boolean).forEach(c=>cls.add(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] || null; },
    appendChild(c) { this.children.push(c); return c; }, insertBefore(c) { this.children.unshift(c); return c; },
    replaceChild(n, o) { const i = this.children.indexOf(o); if (i >= 0) this.children[i] = n; return o; },
    insertAdjacentHTML() {}, removeChild() {}, remove() {}, addEventListener() {}, closest() { return null; },
    classList: { add(...a){a.forEach(x=>cls.add(x));}, remove(...a){a.forEach(x=>cls.delete(x));}, toggle(){}, contains(x){return cls.has(x);} },
    querySelector() { return null; }, querySelectorAll() { return []; },
    get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
  };
}
function hashOk(u, failPct) {
  let h = 2166136261;
  for (let i = 0; i < u.length; i++) { h ^= u.charCodeAt(i); h = Math.imul(h, 16777619); }
  return (h >>> 0) % 100 >= failPct;
}
const byId = {};
let now = 0, seq = 0, timers = [], loads = [];
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  performance: { now: () => now }, requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
  setTimeout: (fn, ms) => { timers.push({ at: now + (ms || 0), id: ++seq, fn }); return seq; },
  clearTimeout: id => { timers = timers.filter(t => t.id !== id); },
  setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }),
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/s/whaleRep0001', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: { hidden: false, body: makeEl('body'), getElementById: id => byId[id] || (byId[id] = makeEl('div')), createElement: makeEl, createDocumentFragment: () => makeEl('f'), addEventListener: () => {}, querySelectorAll: () => [] },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

const imgs = [];
for (let h = 1; h <= 11; h++) for (let k = 0; k < 100; k++) imgs.push([`site${String(h).padStart(2,'0')}.example`, `https://site${String(h).padStart(2,'0')}.example/m/${k}.jpg`]);
for (let h = 12; h <= 25; h++) for (let k = 0; k < 50; k++) imgs.push([`site${String(h).padStart(2,'0')}.example`, `https://site${String(h).padStart(2,'0')}.example/m/${k}.jpg`]);

ctx.Image = class {
  getAttribute() { return this._s; }
  set src(u) {
    this._s = u; loads.push({ at: now, u });
    timers.push({ at: now + 2, id: ++seq, fn: () => { if (!hashOk(u, 80)) this.onerror(); else this.onload(); } });
  }
};
ctx.setPhase('done');
const perHost = {}, strip = ctx.document.getElementById('siteshotgrids');
strip.querySelectorAll = () => Object.keys(perHost).filter(h => perHost[h] >= 5).slice(0, 18).map(h => ({ getAttribute: () => h }));
ctx.addWallImg = ev => { perHost[ev.domain] = (perHost[ev.domain] || 0) + 1; };
ctx.addWallTile = () => {};
vm.runInContext(`_assetsReady=true; _replayKey=JOB; _replayMedia=${JSON.stringify(imgs)};`, ctx);
ctx.maybeReplay();
while (timers.length && now < 250000) {
  timers.sort((a, b) => a.at - b.at || a.id - b.id);
  const t = timers.shift(); now = t.at; t.fn();
}
let peak = 0, maxHost250 = 0;
loads.forEach((l, i) => {
  peak = Math.max(peak, loads.slice(i).filter(x => x.at < l.at + 1000).length);
  const h = l.u.split('/')[2];
  maxHost250 = Math.max(maxHost250, loads.slice(i).filter(x => x.at < l.at + 250 && x.u.split('/')[2] === h).length);
});
const panels = Object.keys(perHost).filter(h => perHost[h] >= 5).slice(0, 18).length;
console.log(JSON.stringify({ panels, peak, maxHost250, left: vm.runInContext('_wallQ.length', ctx) }));
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
    out = json.loads(r.stdout)
    assert out["panels"] == 18, f"lost site panels under 80% failure: {out}"
    assert out["peak"] <= 23 and out["maxHost250"] <= 6, f"exceeded main request rate: {out}"
    assert out["left"] == 0, out
