"""Guard tests (NRT): 0 polls, 0 idle timers, bounded replay settle, and 0 idle producer rebuilds on finished reports."""
import json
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


def test_finished_report_replay_queue_is_bounded_for_fast_settle():
    """Fails on base: maybeReplay dumps all 2,000 items into _wallQ, churning DOM for ~90s while idle."""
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

const imgs = [];
for (let p = 0; p < 3 && imgs.length < 2000; p++) {
  for (let i = 1; i <= 60 && imgs.length < 2000; i++) {
    for (let k = 0; k < 12 && imgs.length < 2000; k++) {
      imgs.push([`site${String(i).padStart(2, '0')}.example`, `https://site${String(i).padStart(2, '0')}.example/m/${p}_${k}.jpg`]);
    }
  }
}
ctx.setPhase('done');
vm.runInContext(`_assetsReady=true; _replayKey=JOB; _replayMedia=${JSON.stringify(imgs)};`, ctx);
ctx.maybeReplay();
const qLen = vm.runInContext('_wallQ.length', ctx);
const poolLen = ctx.replayPool().length;
if (poolLen < 2000) { console.error('replayPool shrunk:', poolLen); process.exit(1); }
if (qLen > 320) {
  console.error('maybeReplay dumped unbounded queue into _wallQ (causes ~90s idle churn):', qLen);
  process.exit(1);
}
if (qLen < 216) {
  console.error('maybeReplay queued too few items to fill 18 site panels:', qLen);
  process.exit(1);
}
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout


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
