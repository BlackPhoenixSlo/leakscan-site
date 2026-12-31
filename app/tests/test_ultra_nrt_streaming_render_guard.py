"""Guard tests (NRT): <=1 rAF DOM commit/frame, 0 rows rebuilt when unchanged, and 0 forced-layout scroll writes."""
import os
import re
import shutil
import subprocess

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _run_node(body: str):
    node = shutil.which("node")
    assert node, "node required"
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

let domWrites = 0;
let innerHtmlWrites = {};
let scrollWrites = [];

function makeEl(tag, id) {
  const cls = new Set(), listeners = {};
  const styleProxy = new Proxy({}, {
    set(t, k, v) { if (t[k] !== v) { domWrites++; t[k] = v; } else { domWrites++; } return true; },
  });
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: id || '',
    nodeType: 1,
    dataset: {}, attrs: {}, style: styleProxy, children: [], childNodes: [], open: false, hidden: false,
    _html: '', _text: '', _sl: 0, _st: 0,
    get firstChild() { return this.childNodes[0] || this.children[0] || null; },
    get firstElementChild() { return this.children[0] || null; },
    get lastChild() { return this.children[this.children.length - 1] || null; },
    get lastElementChild() { return this.children[this.children.length - 1] || null; },
    get className() { return [...cls].join(' '); },
    set className(v) { domWrites++; cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    get scrollTop() { return this._st; },
    set scrollTop(v) { scrollWrites.push([this.id || this.tagName, 'scrollTop', v]); this._st = v; },
    get scrollLeft() { return this._sl; },
    set scrollLeft(v) { scrollWrites.push([this.id || this.tagName, 'scrollLeft', v]); this._sl = v; },
    setAttribute(k, v) { domWrites++; this.attrs[k] = String(v); },
    getAttribute(k) { return k === 'src' ? (this.src || '') : (k in this.attrs ? this.attrs[k] : null); },
    appendChild(c) {
      domWrites++;
      if (c && c.tagName === 'FRAGMENT') {
        c.childNodes.forEach(x => { if (x.nodeType === 1) this.children.push(x); this.childNodes.push(x); });
        c.childNodes = []; c.children = [];
        return c;
      }
      if (c.nodeType === 1) this.children.push(c);
      this.childNodes.push(c);
      return c;
    },
    insertBefore(c, ref) {
      domWrites++;
      if (c && c.tagName === 'FRAGMENT') {
        const items = c.childNodes.slice();
        c.childNodes = []; c.children = [];
        const idx = ref ? this.children.indexOf(ref) : 0;
        items.reverse().forEach(x => {
          if (x.nodeType === 1) this.children.splice(idx < 0 ? 0 : idx, 0, x);
          this.childNodes.unshift(x);
        });
        return c;
      }
      const idx = ref ? this.children.indexOf(ref) : 0;
      if (c.nodeType === 1) this.children.splice(idx < 0 ? 0 : idx, 0, c);
      this.childNodes.unshift(c);
      return c;
    },
    replaceChild(n, o) {
      domWrites++;
      const i = this.children.indexOf(o);
      if (i >= 0) this.children[i] = n;
      return o;
    },
    removeChild(c) { domWrites++; this.children = this.children.filter(x => x !== c); this.childNodes = this.childNodes.filter(x => x !== c); },
    insertAdjacentHTML(pos, html) { domWrites++; if (String(html).includes('gspanel')) { const p = makeEl('div'); p.className = 'gspanel'; this.children.push(p); this.childNodes.push(p); } },
    remove() { domWrites++; },
    closest() { return null; },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    classList: {
      add(...a) { domWrites++; a.forEach(x => cls.add(x)); },
      remove(...a) { domWrites++; a.forEach(x => cls.delete(x)); },
      toggle(x, f) { domWrites++; f = f === undefined ? !cls.has(x) : f; f ? cls.add(x) : cls.delete(x); },
      contains(x) { return cls.has(x); },
    },
    querySelector(sel) {
      if (sel === '[data-ul]') return this._ul || (this._ul = makeEl('ul'));
      if (sel === '[data-n]') return this._n || (this._n = makeEl('span'));
      if (sel === '.bt>i') return this._bi || (this._bi = makeEl('i'));
      if (sel === '.bv') return this._bv || (this._bv = makeEl('span'));
      if (sel === '.bv b') return this._bvb || (this._bvb = makeEl('b'));
      if (sel === '.tk') return this._tk || (this._tk = makeEl('span'));
      if (sel === 'a.tu') return this._tu || (this._tu = makeEl('a'));
      if (sel === '.fill') return this._fill || (this._fill = makeEl('span'));
      if (sel === 'img') return this._img || (this._img = makeEl('img'));
      if (sel.startsWith('details[data-dom="')) {
        const d = sel.slice('details[data-dom="'.length, -2);
        return this.children.find(c => c.attrs['data-dom'] === d) || null;
      }
      if (sel.startsWith('li[data-dom="')) {
        const d = sel.slice('li[data-dom="'.length, -2);
        return this.children.find(c => c.attrs['data-dom'] === d) || null;
      }
      if (sel === '.gspanel') return this.children.find(c => c.classList.contains('gspanel')) || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.wtile') return this.children.filter(c => c.classList.contains('wtile'));
      if (sel === '.gspanel') return this.children.filter(c => c.classList.contains('gspanel'));
      if (sel === '.gspanel:not(.cseshot)') return this.children.filter(c => c.classList.contains('gspanel') && !c.classList.contains('cseshot'));
      return [];
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      domWrites++;
      if (this.id) innerHtmlWrites[this.id] = (innerHtmlWrites[this.id] || 0) + 1;
      this._html = String(v);
      if (this._html.includes('class="gspanel')) {
        const p = makeEl('div'); p.className = 'gspanel gsmob';
        this.children = [p]; this.childNodes = [p];
      }
    },
    get textContent() {
      if (this.childNodes.length && this.childNodes.every(c => c.nodeType === 3)) {
        return this.childNodes.map(c => c.data).join('');
      }
      return this._text;
    },
    set textContent(v) { domWrites++; this._text = String(v); this.childNodes = []; this.children = []; },
    get childElementCount() { return this.children.length; },
  };
  return el;
}

const byId = {};
const rafQ = [];
const timeouts = [];
const esList = [];
let nowMs = 1000;
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  performance: { now: () => nowMs },
  requestAnimationFrame: fn => { rafQ.push(fn); return rafQ.length; },
  cancelAnimationFrame: () => {},
  setTimeout: (fn, ms) => { timeouts.push({ fn, ms: ms || 0, done: false }); return timeouts.length; },
  clearTimeout: id => { if (id && timeouts[id - 1]) timeouts[id - 1].done = true; },
  setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }),
  EventSource: function(u) {
    this.url = u; this.ls = {}; this.readyState = 1;
    this.addEventListener = (t, f) => { (this.ls[t] = this.ls[t] || []).push(f); };
    this.fire = (t, data) => { (this.ls[t] || []).forEach(f => f({ data: JSON.stringify(data) })); };
    this.close = () => {};
    esList.push(this);
  },
  Image: function() {
    const im = makeEl('img');
    Object.defineProperty(im, 'src', {
      get() { return this._src || ''; },
      set(v) { this._src = String(v); if (this.onload) this.onload(); },
    });
    return im;
  },
  location: { pathname: '/s/streamTest01', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: {
    hidden: false, body: makeEl('body', 'body'),
    getElementById: id => byId[id] || (id.startsWith('__') ? null : (byId[id] = makeEl('div', id))),
    createElement: tag => makeEl(tag),
    createTextNode: s => ({ nodeType: 3, data: String(s), appendData(x) { domWrites++; this.data += String(x); } }),
    createDocumentFragment: () => makeEl('fragment'),
    addEventListener: () => {}, querySelectorAll: () => [],
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);
BODY
"""
    r = subprocess.run(
        [node, "-e", harness.replace("BODY", body), os.path.join(ULTRA, "live_stream_site.py")],
        capture_output=True, text=True, timeout=15,
    )
    assert r.returncode == 0, r.stderr or r.stdout


def test_streaming_events_coalesce_into_single_raf_commit_per_frame():
    """Fails on base: onBatch + scan lines mutate DOM synchronously outside a single per-frame rAF commit."""
    _run_node(r"""
const rep = (tot) => ({
  total: tot, likely: tot, possible: 0, pages: 10, direct_media: tot - 10,
  domains: Array.from({ length: 25 }, (_, i) => ({ domain: `site${i + 1}.example`, n: Math.floor(tot / 25) })),
  aliases: ['janedoee'], phase: 'scanning',
  cse_sites: Array.from({ length: 20 }, (_, i) => ({ domain: `cse${i}.example`, occ: 10 })),
  top_leaks: ['https://site1.example/p/1'], google_total: 1000, handle: 'janedoee', quote: 300, mega: [],
});
const st = (tot, seq) => ({
  seq, total: tot, pages: 10, mode: 'report', status: 'scanning', done: false,
  asset_counts: { gallery: 0, cse: 0, grids: 0, linkcards: 0, gimages: 0 },
  report: rep(tot),
  by_domain: { 'site1.example': [{ url: 'https://site1.example/m/1.jpg', kind: 'image', bucket: 'LIKELY' }] },
  scan: { running: true, status: 'crawling', handle: 'janedoee', phase: 'crawl', step_idx: 3, prog: [5, 25] },
});
const streamEs = esList.find(x => String(x.url).includes('/api/stream'));
ctx.streamScan();
const scanEs = esList.find(x => String(x.url).includes('/api/scan/stream'));

// Initial snapshot
streamEs.fire('snapshot', st(250, 1));
for (let i = 0; i < 10 && rafQ.length; i++) { nowMs += 200; rafQ.shift()(nowMs); }
timeouts.forEach(t => { if (!t.done && t.ms === 0) { t.done = true; t.fn(); } });
for (let i = 0; i < 10 && rafQ.length; i++) { nowMs += 200; rafQ.shift()(nowMs); }

domWrites = 0;
scrollWrites.length = 0;
rafQ.length = 0;

// Fire 3 batches + 2 console line events within ONE animation frame!
for (let k = 1; k <= 3; k++) {
  const evs = Array.from({ length: 20 }, (_, i) => ({
    seq: k * 20 + i, domain: 'site1.example', url: `https://site1.example/m/${k}_${i}.jpg`, kind: 'image', bucket: 'LIKELY',
  }));
  streamEs.fire('batch', { events: evs, state: st(250 + k * 20, k + 1) });
}
scanEs.fire('lines', { lines: ['[crawl] line A', '[crawl] line B'], scan: { running: true, status: 'crawling' } });
scanEs.fire('lines', { lines: ['[crawl] line C'], scan: { running: true, status: 'crawling' } });

if (domWrites !== 0) {
  console.error('SSE handlers wrote to DOM synchronously before rAF commit:', domWrites);
  process.exit(1);
}
if (rafQ.length !== 1) {
  console.error('Expected exactly 1 batched rAF scheduled for the frame, got:', rafQ.length);
  process.exit(1);
}
// Run the single rAF commit
nowMs += 16;
rafQ.shift()(nowMs);
if (!byId.scanlog.textContent.includes('[crawl] line C')) {
  console.error('scanlog missing batched lines:', byId.scanlog.textContent);
  process.exit(1);
}
if (scrollWrites.length !== 0) {
  console.error('forced-layout scrollTop/scrollLeft writes occurred during commit:', scrollWrites);
  process.exit(1);
}
""")


def test_unchanged_report_rebuilds_zero_rows_and_does_zero_dom_writes():
    """Fails on base: applyReport rebuilds #gsites/#gtop via innerHTML and mutates 60 groups/22 bars on every unchanged call."""
    _run_node(r"""
const domains = Array.from({ length: 60 }, (_, i) => ({ domain: `site${i + 1}.example`, n: 200 - i }));
const byDom = {};
domains.forEach(d => {
  byDom[d.domain] = [
    { url: `https://${d.domain}/p/1`, kind: 'page', bucket: 'LIKELY' },
    { url: `https://${d.domain}/m/1.jpg`, kind: 'image', bucket: 'LIKELY' },
  ];
});
const rep = {
  total: 10000, likely: 9000, possible: 1000, pages: 1000, direct_media: 9000,
  domains, aliases: ['janedoee'], phase: 'done',
  cse_sites: Array.from({ length: 40 }, (_, i) => ({ domain: `cse${i}.example`, occ: 50 - i })),
  top_leaks: Array.from({ length: 12 }, (_, i) => `https://site${i + 1}.example/p/1`),
  google_total: 42800, handle: 'janedoee', quote: 500, monthly: 250, mega: [],
};
const state = {
  seq: 10, total: 10000, pages: 1000, mode: 'report', status: 'done', done: true,
  asset_counts: { gallery: 0, cse: 0, grids: 0, linkcards: 0, gimages: 0 },
  report: rep, by_domain: byDom,
  scan: { running: false, status: 'complete', handle: 'janedoee', phase: 'done', step_idx: 7, prog: null },
};

// First paint
ctx.applyReport(rep, byDom);
ctx.setStatus(state);
for (let i = 0; i < 10 && rafQ.length; i++) { nowMs += 200; rafQ.shift()(nowMs); }
timeouts.forEach(t => { if (!t.done && t.ms === 0) { t.done = true; t.fn(); } });
for (let i = 0; i < 10 && rafQ.length; i++) { nowMs += 200; rafQ.shift()(nowMs); }

// Reset counters and re-apply the EXACT same report 5 times
domWrites = 0;
innerHtmlWrites = {};
for (let i = 0; i < 5; i++) {
  ctx.applyReport(rep, byDom);
  ctx.setStatus(state);
  for (let j = 0; j < 10 && rafQ.length; j++) { nowMs += 200; rafQ.shift()(nowMs); }
  timeouts.forEach(t => { if (!t.done && t.ms === 0) { t.done = true; t.fn(); } });
  for (let j = 0; j < 10 && rafQ.length; j++) { nowMs += 200; rafQ.shift()(nowMs); }
}
if (Object.keys(innerHtmlWrites).length > 0) {
  console.error('unchanged report rebuilt innerHTML:', innerHtmlWrites);
  process.exit(1);
}
if (domWrites !== 0) {
  console.error('unchanged report still performed DOM writes:', domWrites);
  process.exit(1);
}
""")


def test_no_forced_layout_scrolltop_in_stream_scan_js():
    """Fails on base: streamScan assigns log.scrollTop = 1e9 right after writing log.textContent."""
    src = open(os.path.join(ULTRA, "live_stream_site.py"), encoding="utf-8").read()
    m = re.search(r"<script>\n(.*?)\n</script>", src, re.S)
    assert m
    assert "log.scrollTop=1e9" not in m.group(1), "log.scrollTop=1e9 forces synchronous layout on every scan console batch"


_STATE = r"""
const rep = (tot, sites, phase) => ({
  total: tot, likely: tot, possible: 0, pages: 0, direct_media: tot,
  domains: [{ domain: 'site1.example', n: tot }], aliases: ['janedoee'], phase: phase || 'scanning',
  cse_sites: Array.from({ length: sites }, (_, i) => ({ domain: `cse${i}.example`, occ: 1 })),
  top_leaks: [], google_total: 1000 + sites, handle: 'janedoee', quote: 300, mega: [],
});
const st = (tot, seq, sites, phase) => ({
  seq, total: tot, pages: 0, mode: 'report', status: 'x', done: false,
  asset_counts: { gallery: 0, cse: 0, grids: 0, linkcards: 0, gimages: 0 },
  report: rep(tot, sites || 0, phase), by_domain: {},
  scan: { running: phase !== 'done', status: 'crawling', handle: 'janedoee', phase: 'crawl', step_idx: 3, prog: null },
});
const run = n => { for (let i = 0; i < n && rafQ.length; i++) { nowMs += 1000; rafQ.shift()(nowMs); } };
const need = (ok, ...a) => { if (!ok) { console.error(...a); process.exit(1); } };
const es = esList.find(x => String(x.url).includes('/api/stream'));
"""


def test_older_pending_state_never_overwrites_a_newer_snapshot():
    """A hidden tab holds its frame; the stream then reconnects with a newer snapshot: coming back must not lower the count."""
    _run_node(_STATE + r"""
es.fire('snapshot', st(10, 1)); run(50);
es.fire('batch', { events: [], state: st(49, 2) });      // waits: no frame while hidden
es.fire('snapshot', st(509, 9));                         // reconnect
run(50);
need(byId.linkpill.textContent === '509 links', 'stale state won:', byId.linkpill.textContent);
""")


def test_scan_end_blocks_the_finished_report_replay_before_the_next_frame():
    """'done' state and 'end' share a frame: the replay (extra leak-site image requests) must already see scandone."""
    _run_node(_STATE + r"""
ctx.streamScan();
const se = esList.find(x => String(x.url).includes('/api/scan/stream'));
es.fire('snapshot', st(10, 1)); run(50);
es.fire('batch', { events: [], state: st(20, 2, 0, 'done') });
se.fire('end', { rc: 0, status: 'complete', running: false });
need(ctx.document.body.classList.contains('scandone'), 'scandone only set in the frame, after the done state');
""")


def test_google_strip_picks_up_a_report_that_lands_while_it_is_building():
    _run_node(_STATE + r"""
let html = '';
const strip = ctx.document.getElementById('gstrip'), add = strip.insertAdjacentHTML;
strip.insertAdjacentHTML = function (p, h) { html += h; return add.call(this, p, h); };
es.fire('snapshot', st(10, 1, 60)); run(2);
es.fire('batch', { events: [], state: st(11, 2, 120) });
run(100);
need(html.includes('cse59.example'), 'first report not drawn');
need(html.includes('cse119.example'), 'second report was swallowed while the strip was still building');
""")


def test_a_renderer_that_throws_does_not_strand_the_rest_of_the_frame():
    _run_node(_STATE + r"""
es.fire('snapshot', st(10, 1)); run(50);
ctx.applyReport = () => { throw new Error('boom'); };
ctx.toast('still here');
es.fire('batch', { events: [], state: st(11, 2) });
let threw = 0;
for (let i = 0; i < 20 && rafQ.length; i++) { nowMs += 1000; try { rafQ.shift()(nowMs); } catch (e) { threw++; } }
need(threw === 1, 'errors:', threw);
need(byId.toast.textContent === 'still here', 'toast stranded behind the broken renderer');
""")


def test_card_saved_at_scan_end_in_a_hidden_tab_has_the_final_count():
    _run_node(_STATE + r"""
let drawn = null;
ctx.buildCard = () => { drawn = vm.runInContext('_lastRep.total', ctx); };
es.fire('snapshot', st(10, 1)); run(50);
es.fire('batch', { events: [], state: st(4440, 2, 0, 'done') });   // no frame runs: hidden
ctx.maybeAutoSaveCard(true);
need(drawn === 4440, 'card drawn with', drawn);
""")
