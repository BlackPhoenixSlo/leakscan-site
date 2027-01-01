"""Regression guards (NH4 BUG): page multi-scan reset, #toplist DOM leak, #scancancel restore, timer/interval/blob leaks."""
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
    open: false,
    hidden: false,
    disabled: false,
    value: '',
    _html: '',
    _text: '',
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k] ?? null; },
    removeAttribute(k) { delete this.attrs[k]; if (k === 'src') this.src = ''; if (k === 'href') this.href = ''; },
    appendChild(c) {
      if (c && c.tagName === 'FRAGMENT') {
        for (const x of c.childNodes) { this.children.push(x); this.childNodes.push(x); }
        c.childNodes = [];
        return c;
      }
      const i = this.children.indexOf(c);
      if (i >= 0) { this.children.splice(i, 1); this.childNodes.splice(i, 1); }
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
      const old = this.children.indexOf(c);
      if (old >= 0) { this.children.splice(old, 1); this.childNodes.splice(old, 1); }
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
    set innerHTML(v) {
      this._html = String(v);
      if (this._html === '') { this.children = []; this.childNodes = []; }
    },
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
byId.scancancel.textContent = '■ Cancel';

const activeTimeouts = new Map();
const activeIntervals = new Map();
let nextTid = 1, nextIid = 1;
const fetchCalls = [];
const revokedBlobs = [];
let blobSeq = 1;

const FakeURL = class extends URL {
  static createObjectURL() { return 'blob:http://127.0.0.1/' + (blobSeq++); }
  static revokeObjectURL(u) { revokedBlobs.push(u); }
};
class FakeES {
  constructor(url) { this.url = url; this.readyState = 1; this.listeners = {}; this.closed = false; FakeES.instances.push(this); }
  addEventListener(k, fn) { (this.listeners[k] = this.listeners[k] || []).push(fn); }
  emit(k, data) { (this.listeners[k] || []).forEach(fn => fn({ data: JSON.stringify(data) })); }
  close() { this.closed = true; this.readyState = 2; }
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
  URL: FakeURL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent,
  CSS: { escape: s => s },
  performance: { now: () => 1000 },
  requestAnimationFrame: () => 0,
  cancelAnimationFrame: () => {},
  setTimeout: (fn, ms) => { const id = nextTid++; activeTimeouts.set(id, { fn, ms: ms || 0 }); return id; },
  clearTimeout: id => { activeTimeouts.delete(id); },
  setInterval: (fn, ms) => { const id = nextIid++; activeIntervals.set(id, { fn, ms: ms || 0 }); return id; },
  clearInterval: id => { activeIntervals.delete(id); },
  document: doc,
  location: { pathname: '/', search: '', host: '127.0.0.1:8090', origin: 'http://127.0.0.1:8090' },
  history: { pushState(_s, _t, u) { ctx.location.pathname = u; } },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  sessionStorage: {},
  Image: function () { return makeEl('img'); },
  EventSource: FakeES,
  fetch: (url, opts) => {
    fetchCalls.push({ url, method: (opts && opts.method) || 'GET' });
    if (String(url).startsWith('/api/scan')) {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, slug: 'scanSlug0002', share: '/s/scanSlug0002' }), text: () => Promise.resolve('{}') });
    }
    return Promise.resolve({ ok: true, json: () => Promise.resolve([]), text: () => Promise.resolve('[]') });
  },
  addEventListener() {},
  matchMedia: () => ({ matches: false }),
  confirm: () => true,
  window: null,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);
"""


def test_toplist_and_report_containers_do_not_accumulate_across_20_scans():
    """Fails on main: resetReportTiles clears _topMap without clearing #toplist, leaking 14 rows/scan (280 after 20)."""
    _run_node(_HARNESS + r"""
for (let si = 0; si < 20; si++) {
  ctx.resetReportTiles();
  const domains = [];
  const byDom = {};
  for (let d = 0; d < 14; d++) {
    const dom = `s${si}_d${d}.example`;
    domains.push({ domain: dom, n: 20 - d, s: si * 100 + d });
    byDom[dom] = [{ url: `https://${dom}/janedoee/${si}_${d}.jpg`, kind: 'image', bucket: 'LIKELY' }];
  }
  ctx.applyReport({
    phase: 'done', total: 200, likely: 180, possible: 20, pages: 20, direct_media: 180,
    handle: 'janedoee', aliases: ['janedoee', 'alias' + si], domains,
    cse_sites: [{ domain: `s${si}_d0.example`, occ: 5 }],
    top_leaks: [`https://s${si}_d0.example/p`],
    mega: [{ url: `https://mega.nz/f/${si}`, title: 'pack ' + si, site: 'mega.nz' }],
  }, byDom);
}
if (byId.toplist.children.length !== 14) {
  console.error('toplist leaked rows across 20 scans:', byId.toplist.children.length);
  process.exit(1);
}
ctx.resetReportTiles();
if (byId.toplist.children.length !== 0 || byId.feed.innerHTML !== '' || byId.gstrip.innerHTML !== ''
    || byId.gsites.innerHTML !== '' || byId.gtop.innerHTML !== '' || byId.megalist.innerHTML !== ''
    || byId.chips.innerHTML !== '') {
  console.error('resetReportTiles left stale DOM in report containers');
  process.exit(1);
}
""")


def test_cancel_button_restored_on_scan_2_and_timers_and_blobs_cleaned():
    """Fails on main: #scancancel stays 'Copy log' on scan 2, lobby interval & stagger timers & card blobs leak."""
    _run_node(_HARNESS + r"""
// 1) Boot on '/' starts lobby 4s interval; starting a scan must stop it
const intervalsBefore = activeIntervals.size;
if (intervalsBefore < 1) { console.error('expected landing intervals to start'); process.exit(1); }

// 2) Finish scan 1 via real streamScan 'end' event -> #scancancel switches to Copy log + schedules 900ms auto-card timer
ctx.streamScan();
FakeES.instances[FakeES.instances.length - 1].emit('end', { rc: 0 });
if (byId.scancancel.textContent !== '⧉ Copy log') {
  console.error('expected scancancel to switch to Copy log on scan end, got:', byId.scancancel.textContent);
  process.exit(1);
}

// 3) Queue staggered timers (renderShots + onSnapshot seed + maybeShowCardPopup + streamScan end) + preview blobs
ctx.renderShots([{ src: 'a.jpg', domain: 'a.example' }, { src: 'b.jpg', domain: 'b.example' }]);
ctx.onSnapshot({ _snap: {
  seq: 1, total: 10, mode: 'report', status: 'scanning', done: false, scan_enabled: true,
  report: { phase: 'scanning', total: 10, likely: 10, possible: 0, pages: 2, direct_media: 8, domains: [], aliases: [] },
  by_domain: {}, scan: { running: true, handle: 'janedoee', status: 'scanning' },
  recent: [{ domain: 'a.example', url: 'https://a.example/1.jpg', kind: 'image' },
           { domain: 'b.example', url: 'https://b.example/2.jpg', kind: 'image' }],
}});
ctx.maybeShowCardPopup({ phase: 'done', total: 10 });
ctx.showCardPop('blob:http://127.0.0.1/first', 'c1.png');
ctx.showCardPop('blob:http://127.0.0.1/second', 'c2.png');
if (!revokedBlobs.includes('blob:http://127.0.0.1/first')) {
  console.error('showCardPop did not revoke previous preview blob URL:', revokedBlobs);
  process.exit(1);
}

// 4) Start scan 2 via scango.onclick (simulated): transitions '/' -> '/s/scanSlug0002' & calls resetReportTiles
(async () => {
  byId.scanhandle.value = 'janedoee';
  await byId.scango.onclick();

  // Lobby 4s interval must be cleared (only _pollId may remain if scanning)
  const lobbyIntervals = [...activeIntervals.values()].filter(x => x.ms === 4000);
  if (lobbyIntervals.length !== 0) {
    console.error('leaked 4s landing loadSessions interval onto /s/<slug>:', lobbyIntervals.length);
    process.exit(1);
  }

  // Preview blob from scan 1 must be revoked on reset
  if (!revokedBlobs.includes('blob:http://127.0.0.1/second')) {
    console.error('resetReportTiles did not revoke active card preview blob URL:', revokedBlobs);
    process.exit(1);
  }

  // Staggered scan 1 timers (130ms/120ms/1500ms) must be cleared (only 120ms scrollIntoView from scango allowed)
  const staleTimers = [...activeTimeouts.values()].filter(x => x.ms === 130 || x.ms === 1500 || x.ms === 900);
  if (staleTimers.length !== 0) {
    console.error('resetReportTiles leaked scan 1 timers:', staleTimers);
    process.exit(1);
  }

  // #scancancel must be restored to '■ Cancel' and POST /api/scan/cancel
  if (byId.scancancel.textContent !== '■ Cancel') {
    console.error('#scancancel stayed broken on scan 2:', byId.scancancel.textContent);
    process.exit(1);
  }
  fetchCalls.length = 0;
  byId.scancancel.onclick();
  if (!fetchCalls.some(c => c.url.includes('/api/scan/cancel') && c.method === 'POST')) {
    console.error('#scancancel.onclick did not POST /api/scan/cancel on scan 2:', fetchCalls);
    process.exit(1);
  }
})().catch(e => { console.error(e); process.exit(1); });
""")


def test_slow_inflight_fetches_and_images_from_scan1_never_overwrite_scan2():
    """Fails on unguarded reset: slow /api/state, /api/assets, /api/domain-links retry, and wall Image from scan 1 pollute scan 2."""
    _run_node(_HARNESS + r"""
const deferred = [];
const imgs = [];
ctx.Image = function () { const im = makeEl('img'); imgs.push(im); return im; };
ctx.fetch = (url) => new Promise((res, rej) => { deferred.push({ url: String(url), res, rej }); });

ctx.setPhase('scanning');
// 1) Fire in-flight /api/state poll, /api/assets, failed /api/domain-links on an open group, and a wall Image during scan 1
ctx._pollTick();
ctx.refreshAssetsIfGrew({ gallery: 2 });
ctx.pushWall({ domain: 'old.example', url: 'https://old.example/old.jpg', kind: 'image' });
for (const [id, t] of [...activeTimeouts.entries()]) {
  if (t.ms === 0) { activeTimeouts.delete(id); t.fn(); }
}
const det = makeEl('details');
det.open = true; det.setAttribute('data-dom', 'old.example'); det.dataset.want = '10';
ctx.loadDomainLinks(det);

// 2) Reset for scan 2 BEFORE any of scan 1's slow responses arrive
ctx.resetReportTiles();
ctx.setPhase('scanning');
const tidsBefore = new Set(activeTimeouts.keys());

// 3) Resolve/reject all of scan 1's slow requests & slow wall Image
for (const d of deferred) {
  if (d.url.includes('/api/state')) {
    d.res({ ok: true, json: () => Promise.resolve({
      seq: 9, mode: 'report', status: 'stale', done: true,
      report: { phase: 'done', total: 999, likely: 999, possible: 0, pages: 0, direct_media: 999, domains: [{ domain: 'old.example', n: 999, s: 1 }], aliases: [] },
      by_domain: { 'old.example': [{ url: 'https://old.example/a.jpg', kind: 'image' }] },
      scan: { running: false, handle: 'old', status: 'done' },
    }) });
  } else if (d.url.includes('/api/assets')) {
    d.res({ ok: true, json: () => Promise.resolve({ gallery: [{ domain: 'old.example', src: 'old.jpg' }], cse: [], grids: [], linkcards: [], gimages: [] }) });
  } else if (d.url.includes('/api/domain-links')) {
    d.rej(new Error('network fail'));
  }
}
if (imgs.length && imgs[0].onload) imgs[0].onload();

Promise.resolve().then(() => Promise.resolve()).then(() => {
  // Scan 1 state must NOT overwrite scan 2 (s_total must stay empty/0, not 999)
  if (byId.s_total.textContent === '999') {
    console.error('stale /api/state from scan 1 overwrote scan 2!');
    process.exit(1);
  }
  // Scan 1 assets must NOT land on scan 2
  if (vm.runInContext('_lastAssets !== null || _pAst !== null', ctx)) {
    console.error('stale /api/assets from scan 1 landed on scan 2!');
    process.exit(1);
  }
  // Scan 1 slow wall Image must NOT land in scan 2's wall queue
  if (vm.runInContext('_pWall.length', ctx) !== 0 || byId.livewall.children.length !== 0) {
    console.error('stale wall Image from scan 1 landed on scan 2!');
    process.exit(1);
  }
  // Detached scan 1 <details open> must NOT schedule retry timers on scan 2
  const newTimers = [...activeTimeouts.keys()].filter(id => !tidsBefore.has(id));
  if (newTimers.length !== 0) {
    console.error('detached scan 1 domain-links scheduled retry timers after reset:', newTimers);
    process.exit(1);
  }
}).catch(e => { console.error(e); process.exit(1); });
""")


def test_export_list_of_the_old_report_never_lands_in_the_new_one():
    """Fails without the guard: a slow /api/links answer fills #exportbox after the next scan started, and the button stays 'loading…'."""
    _run_node(_HARNESS + r"""
let answer;
ctx.fetch = url => String(url).includes('/api/links') ? new Promise(res => { answer = res; }) : Promise.resolve({ ok: true, json: () => Promise.resolve({}), text: () => Promise.resolve('') });
const flush = () => ctx._flushNow();
ctx.loadExport(); flush();
if (byId.exportload.textContent !== 'loading…') { console.error('button:', byId.exportload.textContent); process.exit(1); }
byId.wallcount.textContent = '20 shown';
const slow = []; ctx.Image = function () { const im = makeEl('img'); im.complete = false; slow.push(im); return im; };
ctx.setPhase('scanning'); ctx.pushWall({ domain: 'old.example', url: 'https://old.example/old.jpg', kind: 'image' });
for (const [id, t] of [...activeTimeouts.entries()]) if (t.ms === 0) { activeTimeouts.delete(id); t.fn(); }
if (slow.length !== 1 || !slow[0].src) { console.error('no wall image'); process.exit(1); }
ctx.resetReportTiles(); ctx.setPhase('scanning'); ctx._schedCommit(); flush();
if (slow[0].src !== '') { console.error('old wall image still loading'); process.exit(1); }
answer({ text: () => Promise.resolve('https://old.example/janedoee/1\n') });
setImmediate(() => {
  flush();
  if (String(byId.exportbox.value || '').includes('old.example')) { console.error('old links in the new report'); process.exit(1); }
  if (byId.exportload.textContent === 'loading…' || byId.exportload.disabled) { console.error('button stuck'); process.exit(1); }
  if (byId.wallcount.textContent !== '0 shown') { console.error('wall count of the old report:', byId.wallcount.textContent); process.exit(1); }
});
""")


def test_live_tiles_share_wall_width_and_stale_poll_never_restarts_scanning():
    """Fails before fix: live shot tiles hit /media at w=520 (duplicating wall w=360), lagged /api/state reverts done->scanning after scandone, and maybeShowCardPopup double-builds after maybeAutoSaveCard."""
    _run_node(_HARNESS + r"""
// 1) renderLiveSiteTiles must request /media at w=360 (same cache key as pumpWall) instead of w=520
ctx.setPhase('scanning');
ctx.applyReport({
  phase: 'scanning', total: 5, likely: 5, possible: 0, pages: 0, direct_media: 5,
  handle: 'janedoee', aliases: [], domains: [{ domain: 'a.example', n: 5, s: 1 }],
}, { 'a.example': [{ url: 'https://a.example/m0000.jpg', kind: 'image', bucket: 'LIKELY' }] });
const shotHtml = byId.shotgrid.children.map(c => c.innerHTML).join('');
if (!shotHtml.includes('&w=360') || shotHtml.includes('&w=520')) {
  console.error('renderLiveSiteTiles used mismatched /media width:', shotHtml);
  process.exit(1);
}

// 2) A lagged /api/state with scan.running=true or older seq arriving after scandone must not revert PHASE to scanning
let resolvePoll;
ctx.fetch = url => String(url).includes('/api/state')
  ? new Promise(res => { resolvePoll = res; })
  : Promise.resolve({ ok: true, json: () => Promise.resolve({}), text: () => Promise.resolve('') });
ctx._pollTick();
ctx.onBatch({ data: JSON.stringify({
  events: [],
  state: { seq: 50, mode: 'report', status: 'done', done: true,
    report: { phase: 'done', total: 20, likely: 20, possible: 0, pages: 0, direct_media: 20, domains: [], aliases: [] },
    by_domain: {}, scan: { running: false, handle: 'janedoee', status: 'done' } },
}) });
ctx._flushNow();
body.classList.add('scandone');
ctx.setPhase('done');
resolvePoll({ ok: true, json: () => Promise.resolve({
  seq: 40, mode: 'report', status: 'scanning', done: false,
  report: { phase: 'scanning', total: 10, likely: 10, possible: 0, pages: 0, direct_media: 10, domains: [], aliases: [] },
  by_domain: {}, scan: { running: true, handle: 'janedoee', status: 'scanning' },
}) });

// 3) maybeShowCardPopup timer must skip buildCard once maybeAutoSaveCard has already saved for this JOB
let cardBuilds = 0;
ctx.buildCard = () => { cardBuilds++; };
ctx.maybeShowCardPopup({ phase: 'done', total: 20 });
ctx.maybeAutoSaveCard(true);
for (const [id, t] of [...activeTimeouts.entries()]) {
  if (t.ms === 1500) { activeTimeouts.delete(id); t.fn(); }
}

setImmediate(() => {
  if (body.classList.contains('phase-scanning') || !body.classList.contains('phase-done')) {
    console.error('stale /api/state reverted phase back to scanning after scandone');
    process.exit(1);
  }
  if (cardBuilds !== 1) {
    console.error('expected 1 buildCard call (auto-save only), got:', cardBuilds);
    process.exit(1);
  }
});
""")


def test_card_popup_still_opens_after_a_live_scan_with_one_build():
    """Fails before fix: after a scan that ends well the auto-saved card cancelled the results popup, so it never opened."""
    _run_node(_HARNESS + r"""
const g2d = new Proxy({}, { get: (_t, k) => k === 'measureText' ? t => ({ width: String(t).length }) : () => new Proxy({}, { get: () => () => {} }), set: () => true });
let builds = 0, saves = 0;
doc.createElement = tag => {
  const el = makeEl(tag);
  if (tag === 'canvas') { el.getContext = () => g2d; el.toBlob = cb => { builds++; cb({}); }; }
  if (tag === 'a') el.click = () => { saves++; };
  return el;
};
byId.cardimg.complete = true; byId.cardimg.naturalWidth = 1080;
const fire = ms => { for (const [id, t] of [...activeTimeouts.entries()]) if (t.ms === ms) { activeTimeouts.delete(id); t.fn(); } };
const settle = async () => { for (let i = 0; i < 12; i++) { await new Promise(r => setImmediate(r)); fire(0); } };
const shown = () => byId.cardpop.classList.contains('show');
const fail = m => { console.error(m, { builds, saves, shown: shown() }); process.exit(1); };
const done = { phase: 'done', total: 20, likely: 20, possible: 0, pages: 0, direct_media: 20, handle: 'janedoee', domains: [], aliases: [] };

(async () => {
  // 1) usual end: auto-save 900 ms after 'end', popup due 1500 ms after 'done'
  ctx.setPhase('done'); ctx.applyReport(done, {}); ctx.maybeAutoSaveCard(true);
  await settle(); fire(1500); await settle();
  if (builds !== 1 || saves !== 1 || !shown()) fail('live scan end must save the card once and open the popup from the same build');
  fire(4000);
  if (revokedBlobs.includes(byId.carddl.href)) fail('popup download link was revoked while the popup is open');

  // 2) 'end' came late: the preview popup opened first and was closed; the auto-save must not open it again
  ctx.resetReportTiles(); vm.runInContext("_cardAutoSaved=''", ctx); builds = saves = 0;
  if (shown()) fail('new scan must close the popup');
  ctx.applyReport(done, {}); fire(1500); await settle();
  if (builds !== 1 || !shown()) fail('late end: preview popup must open');
  byId.cardclose.onclick();
  ctx.maybeAutoSaveCard(true); await settle();
  if (saves !== 1 || shown()) fail('late end: auto-save must not reopen the closed popup');
})().catch(e => { console.error(e); process.exit(1); });
""")
