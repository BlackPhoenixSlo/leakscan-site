"""Regression guard (NH4 BUG): a live scan flipping to 'done' before SSE 'end' must not trigger /api/replay-media or re-request images."""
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
    disabled: false,
    value: '',
    _html: '',
    _text: '',
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] ?? null; },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(c) {
      if (c && c.tagName === 'FRAGMENT') {
        for (const x of c.childNodes) { this.children.push(x); this.childNodes.push(x); }
        c.childNodes = [];
        return c;
      }
      this.children.push(c); this.childNodes.push(c);
      return c;
    },
    insertBefore(c, ref) {
      if (c && c.tagName === 'FRAGMENT') {
        const items = c.childNodes.slice();
        c.childNodes = [];
        for (const x of items) this.insertBefore(x, ref);
        return c;
      }
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) { this.children.splice(idx, 0, c); this.childNodes.splice(idx, 0, c); }
      else { this.children.push(c); this.childNodes.push(c); }
      return c;
    },
    replaceChild(n, o) {
      const i = this.children.indexOf(o);
      if (i >= 0) { this.children[i] = n; this.childNodes[i] = n; }
      return o;
    },
    insertAdjacentHTML() {},
    removeChild(c) {
      this.children = this.children.filter(x => x !== c);
      this.childNodes = this.childNodes.filter(x => x !== c);
    },
    remove() {},
    addEventListener() {},
    scrollIntoView() {},
    focus() {},
    closest() { return null; },
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      toggle(c, f) { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    querySelector(sel) {
      if (sel === '.bt>i' || sel === '.fill') return { style: {} };
      if (sel === '.tk' || sel === 'a.tu' || sel === '[data-n]' || sel === '[data-ul]' || sel === 'img') return makeEl('span');
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.wtile') return this.children.filter(c => c.className === 'wtile');
      if (sel === '.shot') return this.children.filter(c => c.className === 'shot');
      if (sel === '.hf') return this.children.filter(c => c.className === 'hf');
      return [];
    },
    get firstChild() { return this.childNodes[0] || null; },
    get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; },
    get lastElementChild() { return this.children[this.children.length - 1] || null; },
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v); if (!this._html) { this.children = []; this.childNodes = []; } },
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); },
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

const timers = [];
const rafs = [];
const replayFetches = [];
const imgReqs = [];

class FakeES {
  constructor(url) { this.url = url; this.readyState = 1; this.listeners = {}; FakeES.instances.push(this); }
  addEventListener(k, fn) { (this.listeners[k] = this.listeners[k] || []).push(fn); }
  emit(k, data) { (this.listeners[k] || []).forEach(fn => fn({ data: JSON.stringify(data) })); }
  close() { this.readyState = 2; }
}
FakeES.instances = [];

const body = makeEl('body');
const doc = {
  body,
  head: makeEl('head'),
  hidden: false,
  getElementById: id => byId[id] || null,
  createElement: tag => makeEl(tag),
  createTextNode: s => ({ nodeType: 3, data: String(s), appendData(x) { this.data += x; } }),
  createDocumentFragment: () => ({ tagName: 'FRAGMENT', childNodes: [], appendChild(c) { this.childNodes.push(c); return c; }, insertBefore(c) { this.childNodes.unshift(c); return c; } }),
  querySelectorAll: () => [],
  addEventListener() {},
};

const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent,
  CSS: { escape: s => s },
  performance: { now: () => 1000 },
  requestAnimationFrame: fn => { rafs.push(fn); return rafs.length; },
  cancelAnimationFrame: () => {},
  setTimeout: (fn, ms) => { const rec = { fn, ms: ms || 0, cleared: false }; timers.push(rec); return timers.length; },
  clearTimeout: id => { if (timers[id - 1]) timers[id - 1].cleared = true; },
  setInterval: () => 1,
  clearInterval: () => {},
  document: doc,
  location: { pathname: '/s/liveScan0001', search: '', host: '127.0.0.1:8090', origin: 'http://127.0.0.1:8090' },
  history: { pushState(_s, _t, u) { ctx.location.pathname = u; } },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  sessionStorage: {},
  Image: function () {
    const im = makeEl('img');
    Object.defineProperty(im, 'src', {
      get() { return this._src || ''; },
      set(v) { this._src = v; if (v) imgReqs.push(v); },
    });
    return im;
  },
  EventSource: FakeES,
  fetch: url => {
    const u = String(url);
    if (u.includes('/api/replay-media')) {
      replayFetches.push(u);
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          images: [
            ['a.example', 'https://a.example/img1.jpg'],
            ['a.example', 'https://a.example/img2.jpg'],
            ['b.example', 'https://b.example/img3.jpg'],
          ],
        }),
      });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}), text: () => Promise.resolve('') });
  },
  addEventListener() {},
  matchMedia: () => ({ matches: false }),
  confirm: () => true,
  window: null,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

let nowMs = 1000;
function drain() {
  for (let pass = 0; pass < 6; pass++) {
    let n = 0;
    while (rafs.length && n++ < 20) rafs.shift()(nowMs += 1000);
    for (const t of timers.splice(0)) if (!t.cleared && t.ms <= 50) t.fn();
  }
}
"""


def test_live_scan_flipping_done_before_scan_end_never_fetches_replay_media():
    """Fails before fix: when /api/stream delivers phase='done' shortly before /api/scan/stream 'end' (scandone), maybeReplay/ensureReplayMedia fires /api/replay-media and re-requests images."""
    _run_node(_HARNESS + r"""
// 1) Watch a live scan
ctx.onSnapshot({ data: JSON.stringify({
  seq: 1, mode: 'report', status: 'scanning', done: false, scan_enabled: true,
  report: { phase: 'scanning', total: 20, likely: 20, possible: 0, pages: 0, direct_media: 20,
    handle: 'janedoee', domains: [{ domain: 'a.example', n: 20, s: 1 }], aliases: [] },
  by_domain: { 'a.example': [{ url: 'https://a.example/img1.jpg', kind: 'image' }] },
  scan: { running: true, handle: 'janedoee', status: 'phase 2/2' },
  recent: [{ domain: 'a.example', url: 'https://a.example/img1.jpg', kind: 'image' }],
}) });
drain();
imgReqs.length = 0;

// 2) Scan ends or is cancelled: /api/stream flips to phase='done' BEFORE /api/scan/stream delivers 'end' (so body has NO 'scandone' yet!)
ctx.onBatch({ data: JSON.stringify({
  events: [],
  state: {
    seq: 2, mode: 'report', status: 'done', done: true,
    report: { phase: 'done', total: 60, likely: 60, possible: 0, pages: 0, direct_media: 60,
      handle: 'janedoee', domains: [{ domain: 'a.example', n: 60, s: 2 }], aliases: [] },
    by_domain: { 'a.example': [{ url: 'https://a.example/img1.jpg', kind: 'image' }] },
    scan: { running: false, handle: 'janedoee', status: 'done' },
  },
}) });
ctx.onAssets({ data: JSON.stringify({ gallery: [], cse: [], grids: [], linkcards: [], gimages: [] }) });
// Also simulate an SSE reconnect snapshot arriving in the gap before 'end'
ctx.onSnapshot({ data: JSON.stringify({
  seq: 2, mode: 'report', status: 'done', done: true,
  report: { phase: 'done', total: 60, likely: 60, possible: 0, pages: 0, direct_media: 60,
    handle: 'janedoee', domains: [{ domain: 'a.example', n: 60, s: 2 }], aliases: [] },
  by_domain: { 'a.example': [{ url: 'https://a.example/img1.jpg', kind: 'image' }] },
  scan: { running: false, handle: 'janedoee', status: 'done' },
}) });
drain();

setImmediate(() => {
  drain();
  if (replayFetches.length !== 0) {
    console.error('live scan fetched /api/replay-media before scandone:', replayFetches);
    process.exit(1);
  }
  if (body.classList.contains('replaying') || vm.runInContext('REPLAY', ctx)) {
    console.error('live scan entered REPLAY mode before scandone');
    process.exit(1);
  }
  if (imgReqs.length !== 0) {
    console.error('live scan re-requested images via replay:', imgReqs);
    process.exit(1);
  }
});
""")


def test_opened_finished_report_still_replays_at_most_once_per_scan():
    """Opening an already-finished /s/<slug> (never scanned in this tab) fetches /api/replay-media once and never refetches on reconnect."""
    _run_node(_HARNESS + r"""
const doneSnap = {
  seq: 10, mode: 'report', status: 'done', done: true,
  report: { phase: 'done', total: 60, likely: 60, possible: 0, pages: 0, direct_media: 60,
    handle: 'janedoee', domains: [{ domain: 'a.example', n: 60, s: 2 }], aliases: [] },
  by_domain: { 'a.example': [{ url: 'https://a.example/img1.jpg', kind: 'image' }] },
  scan: { running: false, handle: 'janedoee', status: 'done' },
};
ctx.onSnapshot({ data: JSON.stringify(doneSnap) });
ctx.onAssets({ data: JSON.stringify({ gallery: [], cse: [], grids: [], linkcards: [], gimages: [] }) });
drain();

setImmediate(() => {
  drain();
  // Reconnect snapshot + second assets event on the same finished report must NOT refetch /api/replay-media
  ctx.onSnapshot({ data: JSON.stringify(doneSnap) });
  ctx.onAssets({ data: JSON.stringify({ gallery: [], cse: [], grids: [], linkcards: [], gimages: [] }) });
  drain();
  setImmediate(() => {
    drain();
    if (replayFetches.length !== 1) {
      console.error('expected exactly 1 /api/replay-media fetch for finished report, got:', replayFetches.length);
      process.exit(1);
    }
    if (!body.classList.contains('replaying') || !vm.runInContext('REPLAY', ctx)) {
      console.error('finished report did not start replay');
      process.exit(1);
    }
  });
});
""")
