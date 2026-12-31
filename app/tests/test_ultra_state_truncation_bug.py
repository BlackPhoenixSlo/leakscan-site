"""Regression tests (NFO BUG): /api/state poll preserves full links, honors shrink/removal, waits for settled done, hides lobby on /s/<slug>."""
import os
import shutil
import subprocess

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")

_HARNESS_PREAMBLE = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

function makeEl(tag) {
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    className: '',
    dataset: {},
    attrs: {},
    style: {},
    children: [],
    parentNode: null,
    open: false,
    hidden: false,
    _html: '',
    _text: '',
    _listeners: {},
    setAttribute(k, v) { this.attrs[k] = String(v); if (k.startsWith('data-')) this.dataset[k.slice(5)] = String(v); },
    getAttribute(k) { return k === 'href' && this.href != null ? this.href : this.attrs[k]; },
    appendChild(c) {
      if (c && c._isFrag) { c.children.slice().forEach(x => this.appendChild(x)); c.children.length = 0; return c; }
      c.parentNode = this; this.children.push(c); return c;
    },
    insertBefore(c, ref) { c.parentNode = this; this.children.unshift(c); return c; },
    insertAdjacentHTML() {},
    removeChild(c) { this.children = this.children.filter(x => x !== c); c.parentNode = null; },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); },
    fire(ev) { (this._listeners[ev] || []).forEach(fn => fn()); },
    closest() { return null; },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    querySelector(sel) {
      if (sel.startsWith('details[data-dom="')) {
        const dom = sel.slice('details[data-dom="'.length, -2);
        return this.children.find(c => c.attrs['data-dom'] === dom) || null;
      }
      if (sel.startsWith('li[data-dom="')) {
        const dom = sel.slice('li[data-dom="'.length, -2);
        return this.children.find(c => c.attrs['data-dom'] === dom) || null;
      }
      if (sel === '[data-n]') return this._nEl || (this._nEl = { textContent: '' });
      if (sel === '[data-ul]') return this._ulEl;
      if (sel === '.tk') return this._tkEl || (this._tkEl = { textContent: '' });
      if (sel === 'a.tu') return this._aEl || null;
      if (sel === '.bt>i') return this._btI || (this._btI = { style: {} });
      if (sel === '.fill') return this._fill || (this._fill = { style: {} });
      if (sel === '.bv') return this._bv || (this._bv = { innerHTML: '', textContent: '0' });
      if (sel === 'a') return this.querySelectorAll('a')[0] || null;
      if (sel === '.bv b') return { textContent: (this._bv && this._bv.innerHTML.match(/<b>([^<]+)/) || ['','0'])[1] };
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'a') {
        const out = [];
        const walk = n => { (n.children || []).forEach(c => { if (c.tagName === 'A') out.push(c); walk(c); }); };
        walk(this); return out;
      }
      if (sel === 'li[data-status]') return this.children.filter(c => c.tagName === 'LI' && 'status' in c.dataset);
      return [];
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      this.children.length = 0;
      const um = this._html.match(/<ul data-ul>([\s\S]*?)<\/ul>/);
      if (um) {
        this._nEl = { textContent: '' };
        this._ulEl = makeEl('ul');
        this._ulEl.innerHTML = um[1];
      }
      if (this._html.includes('data-status')) {
        const li = makeEl('li'); li.className = 'mut'; li.setAttribute('data-status', '');
        li.textContent = this._html.replace(/<[^>]+>/g, '');
        this.appendChild(li);
      }
      const am = this._html.match(/<a class=tu href="([^"]+)"[^>]*>([^<]*)<\/a>/);
      if (am) {
        this._aEl = makeEl('a');
        this._aEl.setAttribute('href', am[1]);
        this._aEl.href = am[1];
        this._aEl.textContent = am[2];
        this._nEl = { textContent: '' };
      }
    },
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); },
  };
  return el;
}

function boot(pathname) {
  const byId = {};
  const ids = ['groups', 'toplist', 'toppill', 'bars', 'chips', 'h_leaks', 'h_sites', 's_total',
    's_likely', 's_sites', 's_dm', 's_quote', 'band_price', 's_monthly', 's_sites_s',
    'band_total', 'band_totaltx', 'linkpill', 'dompill', 'linkcount', 'subline', 'feed',
    'gsearchsec', 'gstrip', 'gslead', 'galsosec', 'galead', 'gsites', 'gtop', 'shotgrid',
    'shotpill', 'siteshotgrids', 'herofaces', 'livewall', 'wallcount', 'mile', 'reveal',
    'copyall', 'cardbtn', 'cardclose', 'cardpop', 'mailbtn', 'mailto', 'mailmsg', 'sharebtn',
    'exportdl', 'exportdiff', 'dlall', 'dldiff', 'exportload', 'exportcopy', 'exportbox',
    'exportpill', 'cmdcopy', 'scancmdpre', 'scancmd', 'csend', 'cin', 'askform', 'askinput',
    'askans', 'newscanbtn', 'scanhandle', 'scanaliases', 'optnocse', 'optnovar', 'scancancel',
    'scango', 'sessionssec', 'sesslist', 'sesspill', 'progwrap', 'progsteps', 'progtx',
    'statusbadge', 'live', 'livetx', 'foot', 'dmrow', 'clog', 'qr', 'toast',
    'megasec', 'megapill', 'megalist'];
  ids.forEach(id => { byId[id] = makeEl('div'); });
  const intervals = [];
  const fetches = [];
  const ctx = {
    URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
    encodeURIComponent, decodeURIComponent,
    CSS: { escape: s => s },
    performance: { now: () => 0 },
    requestAnimationFrame: () => 0,
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; },
    clearInterval: () => {},
    addEventListener: () => {},
    fetch: (url) => {
      fetches.push(String(url));
      if (ctx._fetchImpl) return ctx._fetchImpl(String(url));
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
    },
    EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
    location: { pathname, search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
    history: { pushState: () => {} },
    document: {
      getElementById: id => byId[id] || null,
      createElement: tag => makeEl(tag),
      createDocumentFragment: () => ({ _isFrag: true, children: [], get childNodes() { return this.children; }, appendChild(c) { this.children.push(c); return c; } }),
      addEventListener: () => {},
      querySelectorAll: () => [],
      body: makeEl('body'),
    },
  };
  ctx.window = ctx;
  vm.runInNewContext(m[1], ctx);
  return { ctx, byId, intervals, fetches };
}
"""


def _run_node(body: str):
    node = shutil.which("node")
    assert node, "node required"
    r = subprocess.run([node, "-e", _HARNESS_PREAMBLE + "\n" + body, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"JS behavior test failed:\n{r.stderr or r.stdout}"


def test_state_poll_does_not_truncate_domain_links():
    """A 25-link / top-50 /api/state update must not wipe 80-link groups or domains 51+."""
    _run_node(r"""
const { ctx, byId } = boot('/s/whaleRep0001');
const domains = [];
const fullByDom = {};
for (let i = 0; i < 60; i++) {
  const dom = `site${String(i + 1).padStart(2, '0')}.example`;
  const n = i === 0 ? 80 : 30;
  domains.push({ domain: dom, n, likely: n });
  fullByDom[dom] = Array.from({ length: n }, (_, k) => ({ url: `https://${dom}/p/${k}`, kind: 'page', bucket: 'LIKELY' }));
}
const rep = { total: 1850, likely: 1850, possible: 0, pages: 1850, direct_media: 0, domains, aliases: ['janedoee'], phase: 'done', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 300 };

ctx.applyReport(rep, fullByDom);
const cappedByDom = {};
domains.slice(0, 50).forEach(d => { cappedByDom[d.domain] = fullByDom[d.domain].slice(0, 25); });
ctx.applyReport(rep, cappedByDom);

const d1 = byId.groups.querySelector('details[data-dom="site01.example"]');
const d56 = byId.groups.querySelector('details[data-dom="site56.example"]');
d1.open = true; d1.fire('toggle');
d56.open = true; d56.fire('toggle');
const li1 = d1._ulEl.querySelectorAll('a').length;
const li56 = d56._ulEl.querySelectorAll('a').length;
if (li1 !== 80 || li56 !== 30) {
  console.error(`TRUNCATED: site01 has ${li1} (want 80), site56 has ${li56} (want 30)`);
  process.exit(1);
}
""")


def test_final_export_shrink_and_removed_domain_update_groups():
    """Links and domains removed by final export must be removed from #groups, #bars, and #toplist, and #toplist links updated."""
    _run_node(r"""
const { ctx, byId } = boot('/s/whaleRep0001');
const mk = (dom, n, pfx) => Array.from({ length: n }, (_, k) => ({ url: `https://${dom}/${pfx || 'p'}/${k}`, kind: 'image', bucket: 'LIKELY' }));
const rep1 = {
  total: 420, likely: 420, possible: 0, pages: 0, direct_media: 420,
  domains: [{ domain: 'keep.example', n: 210 }, { domain: 'drop.example', n: 210 }],
  aliases: ['janedoee'], phase: 'scanning', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 300,
};
ctx.applyReport(rep1, { 'keep.example': mk('keep.example', 210, 'old'), 'drop.example': mk('drop.example', 210, 'old') });

const rep2 = {
  total: 120, likely: 120, possible: 0, pages: 0, direct_media: 120,
  domains: [{ domain: 'keep.example', n: 120 }],
  aliases: ['janedoee'], phase: 'done', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
};
ctx.applyReport(rep2, { 'keep.example': mk('keep.example', 120, 'new') });

if (byId.groups.querySelector('details[data-dom="drop.example"]') !== null) {
  console.error('removed domain drop.example remained in #groups');
  process.exit(1);
}
if (byId.bars.children.some(c => c.dataset.d === 'drop.example')) {
  console.error('removed domain drop.example remained in #bars');
  process.exit(1);
}
if (byId.toplist.querySelector('li[data-dom="drop.example"]') !== null) {
  console.error('removed domain drop.example remained in #toplist');
  process.exit(1);
}
const topKeep = byId.toplist.querySelector('li[data-dom="keep.example"]');
const topA = topKeep && topKeep.querySelector('a.tu');
if (!topA || topA.getAttribute('href') !== 'https://keep.example/new/0' || !topA.textContent.includes('/new/0')) {
  console.error('stale link in #toplist for keep.example:', topA && topA.getAttribute('href'), topA && topA.textContent);
  process.exit(1);
}
const dk = byId.groups.querySelector('details[data-dom="keep.example"]');
dk.open = true; dk.fire('toggle');
const dkLinks = dk._ulEl.querySelectorAll('a').map(a => a.href);
if (dkLinks.length !== 120 || !dkLinks.some(u => u.includes('/new/0'))) {
  console.error(`shrunk domain keep.example had ${dkLinks.length} links, want 120 new links`);
  process.exit(1);
}
""")


def test_reopening_group_after_same_count_link_swap_refetches():
    """When final export replaces N links with N different links (same count), reopening the group must refetch fresh links."""
    _run_node(r"""
const { ctx, byId, fetches } = boot('/s/whaleRep0001');
const mk = (dom, n, pfx) => Array.from({ length: n }, (_, k) => ({ url: `https://${dom}/${pfx}/${k}`, kind: 'image', bucket: 'LIKELY' }));
let serverLinks = mk('site02.example', 24, 'mid');
ctx._fetchImpl = (url) => {
  if (url.startsWith('/api/domain-links')) {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ links: serverLinks }) });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
};

const repMid = {
  total: 24, likely: 24, possible: 0, pages: 0, direct_media: 24,
  domains: [{ domain: 'site02.example', n: 24 }],
  aliases: ['janedoee'], phase: 'scanning', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
};
ctx.applyReport(repMid, { 'site02.example': serverLinks.slice(0, 4) });
const det = byId.groups.querySelector('details[data-dom="site02.example"]');
det.open = true; det.fire('toggle');

let verified = false;
process.on('beforeExit', () => { if (!verified) { console.error('async verification did not complete'); process.exit(1); } });
Promise.resolve().then(() => Promise.resolve()).then(() => {
  const midHrefs = det._ulEl.querySelectorAll('a').map(a => a.href);
  if (!midHrefs.some(u => u.includes('/mid/23'))) {
    console.error('initial expand did not load mid links:', midHrefs.slice(-3));
    process.exit(1);
  }
  det.open = false;
  // Final export swaps all 24 links for 24 different links, same count (24) and same total (24), phase scanning -> done
  serverLinks = mk('site02.example', 24, 'final');
  const repFinal = Object.assign({}, repMid, { phase: 'done' });
  ctx.applyReport(repFinal, { 'site02.example': serverLinks.slice(0, 4) });

  // #toplist must immediately point to final/0
  const topA = byId.toplist.querySelector('li[data-dom="site02.example"]').querySelector('a.tu');
  if (!topA || topA.getAttribute('href') !== 'https://site02.example/final/0') {
    console.error('#toplist kept stale link after swap:', topA && topA.getAttribute('href'));
    process.exit(1);
  }

  // Reopen the group -> must refetch /api/domain-links and show final links
  const prevFetches = fetches.length;
  det.open = true; det.fire('toggle');
  if (fetches.length <= prevFetches) {
    console.error('reopening group after phase change did not refetch /api/domain-links');
    process.exit(1);
  }
  return Promise.resolve().then(() => Promise.resolve()).then(() => {
    const finHrefs = det._ulEl.querySelectorAll('a').map(a => a.href);
    if (!finHrefs.some(u => u.includes('/final/23')) || finHrefs.some(u => u.includes('/mid/'))) {
      console.error('reopened group showed stale links:', finHrefs.slice(0, 5));
      process.exit(1);
    }
    verified = true;
  });
}).catch(err => { console.error(err); process.exit(1); });
""")


def test_state_poll_waits_for_settled_final_report_before_stopping():
    """Poll must keep running if scan end flipped PHASE='done' before final report arrived, then stop after 2 settled polls."""
    _run_node(r"""
const { ctx, intervals, fetches } = boot('/s/whaleRep0001');
const statePoll = intervals.find(x => x.ms === 5000);
if (!statePoll) { console.error('5s state poll not registered'); process.exit(1); }

const baseRep = {
  total: 144, likely: 144, possible: 0, pages: 48, direct_media: 96,
  domains: [{ domain: 'site01.example', n: 144 }],
  aliases: ['janedoee'], phase: 'scanning', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
};
// Scan's end event flipped PHASE='done' before final report arrived (_lastRep.phase is still 'scanning')
ctx.applyReport(baseRep, { 'site01.example': [] });
ctx.setStatus({ scan: { running: false, lines: [] }, report: baseRep, asset_counts: {}, status: 'ok', mode: 'report', seq: 1 });
ctx.setPhase('done');
fetches.length = 0;

// Must NOT stop early while _lastRep.phase === 'scanning'
statePoll.fn();
statePoll.fn();
statePoll.fn();
if (fetches.filter(u => u.startsWith('/api/state')).length !== 3) {
  console.error('Poll stopped early before final report arrived:', fetches);
  process.exit(1);
}

// Now final report arrives (_lastRep.phase === 'done'): 2 grace polls run, 3rd skips
fetches.length = 0;
const doneRep = Object.assign({}, baseRep, { phase: 'done' });
ctx.applyReport(doneRep, { 'site01.example': [] });
ctx.setStatus({ scan: { running: false, lines: [] }, report: doneRep, asset_counts: {}, status: 'ok', mode: 'report', seq: 2 });
statePoll.fn();
statePoll.fn();
statePoll.fn();
statePoll.fn();
const afterDone = fetches.filter(u => u.startsWith('/api/state')).length;
if (afterDone !== 2) {
  console.error(`Expected exactly 2 grace polls after settled done, got ${afterDone}`);
  process.exit(1);
}

// Flipping back to scanning resets the grace counter and resumes polling
ctx.setStatus({ scan: { running: true, lines: [] }, report: baseRep, asset_counts: {}, status: 'scanning', mode: 'report', seq: 3 });
statePoll.fn();
if (fetches.filter(u => u.startsWith('/api/state')).length !== 3) {
  console.error('Poll did not resume after returning to scanning');
  process.exit(1);
}
""")


def test_slug_report_hides_sessions_panel_without_lobby_timer():
    """On /s/<slug>, #sessionssec must be hidden on load and no 4s lobby timer registered; on / it stays visible and polls."""
    _run_node(r"""
const rep = boot('/s/whaleRep0001');
if (rep.byId.sessionssec.hidden !== true) {
  console.error('#sessionssec was not hidden on /s/<slug>');
  process.exit(1);
}
if (rep.intervals.some(x => x.ms === 4000)) {
  console.error('4s lobby timer should not run on /s/<slug>');
  process.exit(1);
}
if (rep.fetches.some(u => u.startsWith('/api/sessions'))) {
  console.error('/api/sessions should not be fetched on /s/<slug>');
  process.exit(1);
}

const home = boot('/');
if (home.byId.sessionssec.hidden !== false) {
  console.error('#sessionssec should stay visible on /');
  process.exit(1);
}
if (!home.intervals.some(x => x.ms === 4000)) {
  console.error('4s lobby timer missing on /');
  process.exit(1);
}
if (!home.fetches.some(u => u.startsWith('/api/sessions'))) {
  console.error('/api/sessions not fetched on /');
  process.exit(1);
}
""")


def test_counter_never_goes_negative_when_first_frame_predates_start():
    """rAF can hand step() a frame time older than performance.now(); the count must stay between old and new."""
    _run_node(r"""
const { ctx, byId } = boot('/s/whaleRep0001');
const frames = [], shown = [];
ctx.performance.now = () => 1000;
ctx.requestAnimationFrame = fn => { frames.push(fn); return 0; };
Object.defineProperty(byId.h_leaks, 'textContent', { set: v => shown.push(String(v)), get: () => shown[shown.length - 1] });
ctx.setNum('h_leaks', 3000);
[900, 990, 1400, 1800].forEach(t => { const f = frames.shift(); if (f) f(t); });
if (shown.length < 5) { console.error('counter did not animate:', shown); process.exit(1); }
if (shown.some(s => s.includes('-'))) { console.error('negative count painted:', shown); process.exit(1); }
if (shown[shown.length - 1].replace(/\D/g, '') !== '3000') { console.error('wrong final count:', shown); process.exit(1); }
""")


def test_open_group_refetches_when_report_changes_during_request():
    """A link answer requested before the final report must not stay in an open group (same count, other links)."""
    _run_node(r"""
const { ctx, byId } = boot('/s/whaleRep0001');
const mk = pfx => Array.from({ length: 24 }, (_, k) => ({ url: `https://site02.example/${pfx}/${k}`, kind: 'image', bucket: 'LIKELY' }));
const pending = [];
ctx._fetchImpl = url => url.startsWith('/api/domain-links')
  ? new Promise(res => pending.push(links => res({ ok: true, status: 200, json: () => Promise.resolve({ links }) })))
  : Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
const rep = {
  total: 24, likely: 24, possible: 0, pages: 0, direct_media: 24, domains: [{ domain: 'site02.example', n: 24 }],
  aliases: ['janedoee'], phase: 'scanning', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
};
const settle = () => new Promise(r => setImmediate(r));
let verified = false;
process.on('beforeExit', () => { if (!verified) { console.error('async verification did not complete'); process.exit(1); } });
(async () => {
  ctx.applyReport(rep, { 'site02.example': mk('mid').slice(0, 4) });
  const det = byId.groups.querySelector('details[data-dom="site02.example"]');
  det.open = true; det.fire('toggle');
  ctx.applyReport(Object.assign({}, rep, { phase: 'done' }), { 'site02.example': mk('final').slice(0, 4) });
  pending.shift()(mk('mid')); await settle();
  if (!pending.length) { console.error('no second request after the report changed'); process.exit(1); }
  pending.shift()(mk('final')); await settle();
  const hrefs = det._ulEl.querySelectorAll('a').map(a => a.href);
  if (hrefs.length !== 24 || hrefs.some(u => !u.includes('/final/'))) { console.error('stale links kept:', hrefs.slice(0, 3)); process.exit(1); }
  verified = true;
})().catch(err => { console.error(err); process.exit(1); });
""")
