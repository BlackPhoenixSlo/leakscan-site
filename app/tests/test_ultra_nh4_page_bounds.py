"""Regression guards (NH4): long-soak page buffer bounds (#scanlog <= 800, wallSeen <= 4000, _ssPool <= 600, _pWall <= 60)."""
import os
import shutil
import subprocess

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _run_node(js_body: str, ultra_dir: str = ULTRA) -> None:
    node = shutil.which("node")
    assert node, "node required"
    p = subprocess.run(
        [node, "-e", js_body, os.path.join(ultra_dir, "live_stream_site.py")],
        capture_output=True, text=True, timeout=20,
    )
    assert p.returncode == 0, f"node guard failed:\nSTDOUT:\n{p.stdout}\nSTDERR:\n{p.stderr}"


_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) { console.error('inline script not found'); process.exit(2); }

let scrollWrites = 0;
function makeEl(tag) {
  const classes = new Set();
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    className: '',
    dataset: {},
    attrs: {},
    style: {},
    children: [],
    childNodes: [],
    hidden: false,
    _text: '',
    _html: '',
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] ?? null; },
    appendChild(c) {
      if (c && c.tagName === 'FRAGMENT') {
        for (const x of c.childNodes) { this.children.push(x); this.childNodes.push(x); }
        c.childNodes = [];
        return c;
      }
      this.children.push(c); this.childNodes.push(c);
      return c;
    },
    insertBefore(c) { this.children.unshift(c); this.childNodes.unshift(c); return c; },
    replaceChild(n, o) { const i = this.children.indexOf(o); if (i >= 0) { this.children[i] = n; this.childNodes[i] = n; } return o; },
    removeChild(c) { this.children = this.children.filter(x => x !== c); this.childNodes = this.childNodes.filter(x => x !== c); },
    insertAdjacentHTML() {},
    remove() {},
    addEventListener() {},
    closest() { return null; },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    querySelector() { return null; },
    querySelectorAll(sel) {
      if (sel === '.wtile') return this.children.filter(c => c.className === 'wtile');
      return [];
    },
    get firstChild() { return this.childNodes[0] || null; },
    get lastElementChild() { return this.children[this.children.length - 1] || null; },
    get scrollTop() { return 0; },
    set scrollTop(_) { scrollWrites++; },
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v); if (this._html === '') { this.children = []; this.childNodes = []; } },
    get textContent() {
      if (this.childNodes.length && this.childNodes[0] && this.childNodes[0].nodeType === 3) {
        return this.childNodes.map(n => n.data || '').join('');
      }
      return this._text;
    },
    set textContent(v) { this._text = String(v); this.children = []; this.childNodes = []; },
    get childElementCount() { return this.children.length; },
  };
  return el;
}

const byId = {};
const ids = ['groups', 'toplist', 'toppill', 'bars', 'chips', 'h_leaks', 'h_sites', 's_total',
  's_likely', 's_sites', 's_dm', 's_quote', 'band_price', 's_monthly', 's_sites_s',
  'band_total', 'band_totaltx', 'linkpill', 'dompill', 'linkcount', 'subline', 'feed',
  'gsearchsec', 'gstrip', 'gslead', 'galsosec', 'galead', 'gsites', 'gtop', 'shotgrid',
  'shotpill', 'siteshotgrids', 'herofaces', 'livewall', 'wallcount', 'wallsub', 'gcard', 'mile', 'reveal',
  'copyall', 'cardbtn', 'cardclose', 'cardpop', 'cardimg', 'carddl', 'mailbtn', 'mailto', 'mailmsg', 'sharebtn',
  'exportdl', 'exportdiff', 'dlall', 'dldiff', 'exportload', 'exportcopy', 'exportbox',
  'exportpill', 'cmdcopy', 'scancmdpre', 'scancmd', 'scanconsole', 'scanpill', 'scanpill2', 'scanlog',
  'csend', 'cin', 'askform', 'askinput', 'askans', 'newscanbtn', 'scanhandle', 'scanaliases',
  'optnocse', 'optnovar', 'scancancel', 'scango', 'sessionssec', 'sesslist', 'sesspill',
  'progwrap', 'progsteps', 'progtx', 'statusbadge', 'live', 'livetx', 'foot', 'dmrow', 'clog', 'qr', 'toast',
  'megasec', 'megapill', 'megalist'];
ids.forEach(id => { byId[id] = makeEl('div'); });

const rafQ = [];
const timeouts = [];
const images = [];
class FakeES {
  constructor(url) { this.url = url; this.readyState = 1; this.ls = {}; FakeES.instances.push(this); }
  addEventListener(k, fn) { (this.ls[k] = this.ls[k] || []).push(fn); }
  fire(k, data) { (this.ls[k] || []).forEach(fn => fn({ data: JSON.stringify(data) })); }
  close() { this.readyState = 2; }
}
FakeES.instances = [];

function FakeImage() {
  const im = makeEl('img');
  images.push(im);
  return im;
}

const doc = {
  body: makeEl('body'),
  head: makeEl('head'),
  hidden: false,
  getElementById: id => byId[id] || null,
  createElement: tag => makeEl(tag),
  createTextNode: s => ({
    nodeType: 3,
    data: String(s),
    appendData(x) { this.data += String(x); },
    deleteData(off, cnt) { this.data = this.data.slice(0, off) + this.data.slice(off + cnt); },
  }),
  createDocumentFragment: () => ({ tagName: 'FRAGMENT', childNodes: [], appendChild(c) { this.childNodes.push(c); return c; }, insertBefore(c) { this.childNodes.unshift(c); return c; } }),
  querySelectorAll: () => [],
  addEventListener() {},
};

const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent,
  CSS: { escape: s => s },
  performance: { now: () => 1000 },
  requestAnimationFrame: fn => { rafQ.push(fn); return rafQ.length; },
  cancelAnimationFrame: () => {},
  setTimeout: (fn, ms) => { timeouts.push({ fn, ms: ms || 0 }); return timeouts.length; },
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  document: doc,
  location: { pathname: '/s/soakTest001', search: '', host: '127.0.0.1:8090', origin: 'http://127.0.0.1:8090' },
  history: { pushState() {} },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  sessionStorage: {},
  Image: FakeImage,
  EventSource: FakeES,
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}), text: () => Promise.resolve('') }),
  addEventListener() {},
  matchMedia: () => ({ matches: false }),
  window: null,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);
"""


def test_scanlog_bounded_at_800_lines_live_and_hidden_without_reflow():
    """Fails on main: #scanlog grows unboundedly to 5,000+ lines over a multi-hour scan."""
    _run_node(_HARNESS + r"""
ctx.streamScan();
const se = FakeES.instances.find(x => String(x.url).includes('/api/scan/stream'));
se.fire('snapshot', { lines: Array.from({ length: 100 }, (_, i) => `init-${i + 1}`), status: 'running', cmd: '' });
while (rafQ.length) rafQ.shift()(1016);

// Stream 5,000 lines in batches, flushing every batch
for (let b = 0; b < 200; b++) {
  const chunk = Array.from({ length: 25 }, (_, i) => `[crawl] line-${b * 25 + i + 1}`);
  se.fire('lines', { lines: chunk, scan: { running: true, status: 'crawling' } });
  while (rafQ.length) rafQ.shift()(1032 + b * 16);
}
const lines1 = byId.scanlog.textContent.split('\n').filter(Boolean);
if (lines1.length !== 800) {
  console.error('scanlog exceeded 800-line cap during live stream:', lines1.length);
  process.exit(1);
}
if (lines1[lines1.length - 1] !== '[crawl] line-5000' || lines1[0] !== '[crawl] line-4201') {
  console.error('scanlog did not retain newest 800 lines:', lines1[0], '...', lines1[lines1.length - 1]);
  process.exit(1);
}
if (scrollWrites !== 0) {
  console.error('forced scrollTop write during scanlog trim:', scrollWrites);
  process.exit(1);
}

// Hidden tab: 2,000 lines arrive without any rAF flush -> pending queue must also stay <= 800
for (let b = 0; b < 80; b++) {
  const chunk = Array.from({ length: 25 }, (_, i) => `[hidden] line-${b * 25 + i + 1}`);
  se.fire('lines', { lines: chunk, scan: { running: true, status: 'crawling' } });
}
const pendLen = vm.runInContext('_pLog.length', ctx);
if (pendLen > 800) {
  console.error('_pLog grew unbounded while hidden:', pendLen);
  process.exit(1);
}
while (rafQ.length) rafQ.shift()(9000);
const lines2 = byId.scanlog.textContent.split('\n').filter(Boolean);
if (lines2.length !== 800 || lines2[lines2.length - 1] !== '[hidden] line-2000') {
  console.error('hidden catch-up scanlog wrong:', lines2.length, lines2[lines2.length - 1]);
  process.exit(1);
}
""")


def test_wall_seen_siteshot_pool_and_pending_wall_bounded():
    """Fails on main: wallSeen, _ssPool, _ssSeen, and hidden _pWall grow without bound."""
    _run_node(_HARNESS + r"""
ctx.setPhase('scanning');

// 1) 10,000 unique wall URLs across 80 hosts -> wallSeen <= 4000
for (let i = 0; i < 10000; i++) {
  const h = `site${i % 80}.example`;
  ctx.pushWall({ domain: h, url: `https://${h}/media/janedoee-${i}.jpg`, kind: 'image' });
}
const wsSize = vm.runInContext('wallSeen.size', ctx);
if (wsSize > 4000) {
  console.error('wallSeen exceeded 4000 cap:', wsSize);
  process.exit(1);
}

// 2) 10,000 feedSiteShot calls across 30 hosts -> every host gets full SS_PER=12, capped at 360
for (let i = 0; i < 10000; i++) {
  const h = `site${i % 30}.example`;
  ctx.feedSiteShot({ src: `/media?u=https%3A%2F%2F${h}%2F${i}.jpg&w=360`, host: h, page: `https://${h}/p/${i}` });
}
const host0Cnt = vm.runInContext("_ssPool.filter(t => t.host === 'site0.example').length", ctx);
if (host0Cnt !== 12) {
  console.error('site0 did not keep full SS_PER=12 images:', host0Cnt);
  process.exit(1);
}
// Then 4,000 more calls across 200 extra hosts -> hard-capped at <= 720
for (let i = 0; i < 4000; i++) {
  const h = `extra${i % 200}.example`;
  ctx.feedSiteShot({ src: `/media?u=https%3A%2F%2F${h}%2F${i}.jpg&w=360`, host: h, page: `https://${h}/p/${i}` });
}
const ssPoolLen = vm.runInContext('_ssPool.length', ctx);
const ssSeenSize = vm.runInContext('_ssSeen.size', ctx);
if (ssPoolLen > 720 || ssSeenSize > 720) {
  console.error('_ssPool/_ssSeen exceeded 720 cap:', ssPoolLen, ssSeenSize);
  process.exit(1);
}

// 3) 200 addWallImg calls while rAF paused (hidden tab) -> _pWall <= 60
rafQ.length = 0;
for (let i = 0; i < 200; i++) {
  const im = makeEl('img');
  im.setAttribute('src', `/media?u=https%3A%2F%2Fhid.example%2F${i}.jpg&w=360`);
  ctx.addWallImg({ domain: 'hid.example', url: `https://hid.example/${i}.jpg`, kind: 'image' }, im);
}
const pWallLen = vm.runInContext('_pWall.length', ctx);
if (pWallLen > 60) {
  console.error('_pWall grew unbounded while hidden:', pWallLen);
  process.exit(1);
}

// 4) pumpWall clears im.onload / im.onerror once settled
if (timeouts.length) timeouts[0].fn();
const img0 = images[images.length - 1];
if (!img0 || typeof img0.onload !== 'function') {
  console.error('pumpWall did not create an Image with onload handler');
  process.exit(1);
}
img0.onload();
if (img0.onload !== null || img0.onerror !== null) {
  console.error('pumpWall did not clear onload/onerror handlers after load');
  process.exit(1);
}
""")


def test_bounded_buffers_keep_google_images_preferred_sites_and_panel_order():
    """Fails when the bounds forget Google image keys, drop a preferred site once the pool is full, or cap the counts the panels are ordered by."""
    _run_node(_HARNESS + r"""
ctx.setPhase('scanning');
const fail = (...a) => { console.error(...a); process.exit(1); };
ctx.pushWall({ domain: 'g.example', url: 'https://g.example', imgsrc: 'data:image/gif;base64,AA', kind: 'image' });
for (let i = 0; i < 5000; i++) ctx.pushWall({ domain: 'a.example', url: `https://a.example/${i}.jpg`, kind: 'image' });
if (!vm.runInContext("wallSeen.has('cse:data:image/gif;base64,AA')", ctx)) fail('Google image forgotten: it would be shown again');
if (vm.runInContext('wallSeen.size', ctx) > 4001) fail('wallSeen unbounded');

const feed = (h, n) => { for (let i = 0; i < n; i++) ctx.feedSiteShot({ src: `/media?u=${h}-${i}`, host: h, page: '' }); };
for (let i = 0; i < 70; i++) feed(`s${i}.example`, 12);
feed('nudostar.tv', 20);
if (vm.runInContext("_ssPool.filter(t => t.host === 'nudostar.tv').length", ctx) !== 12) fail('preferred site lost once the pool was full');
if (vm.runInContext('_ssPool.length', ctx) > 720 + 12 * 9) fail('pool unbounded');
feed('s5.example', 0); for (let i = 100; i < 200; i++) ctx.feedSiteShot({ src: `/media?u=s5-${i}`, host: 's5.example', page: '' });
if (vm.runInContext("_ssHC['s5.example']", ctx) !== 112) fail('panel order counts are capped');

// A reader who scrolled back keeps the text in place: nothing is trimmed under them until they return to the newest line
let top = 0;
Object.defineProperty(byId.scanlog, 'scrollTop', { get: () => top, set() {} });
ctx.streamScan();
const se = FakeES.instances.find(x => String(x.url).includes('/api/scan/stream'));
const push = n => { se.fire('lines', { lines: Array.from({ length: n }, (_, i) => `l${i}`) }); while (rafQ.length) rafQ.shift()(1016); };
const kept = () => byId.scanlog.textContent.split('\n').filter(Boolean).length;
push(700); top = -300; push(400);
if (kept() !== 1100) fail('lines trimmed under a reader who scrolled back:', kept());
top = 0; push(1); top = -300; push(900);
if (kept() !== 800) fail('log not trimmed after the reader returned, or a silent gap after a burst:', kept());
""")
