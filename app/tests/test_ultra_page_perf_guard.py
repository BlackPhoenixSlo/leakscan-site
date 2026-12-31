"""Guard tests (NFO): page render speed, zero forced reflows, instant done counts, chunked card/panels."""
import os
import re
import shutil
import subprocess

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _extract_page_js():
    src = open(os.path.join(ULTRA, "live_stream_site.py"), encoding="utf-8").read()
    m = re.search(r"<script>\n(.*?)\n</script>", src, re.S)
    assert m, "inline <script> not found in live_stream_site.py"
    return m.group(1)


def test_no_forced_reflows_and_render_shots_reveal_preserved():
    js = _extract_page_js()
    assert "offsetWidth" not in js, "forced synchronous reflow (offsetWidth) must not appear in page JS"
    assert "(i++)*130" in js, "deliberate renderShots 130ms/tile reveal must remain intact"


def test_unified_gallery_thumb_width_and_chunked_build_card():
    js = _extract_page_js()
    # Gallery thumbnails must not request w=300 or w=360 alongside renderShots's w=520.
    assert "asset(g.src,300)" not in js
    assert "asset(g.src,360)" not in js
    assert "asset(g.src,520)" in js
    m = re.search(r"async function buildCard\(opts\)\{(.*?)\n\}", js, re.S)
    assert m, "buildCard not found"
    body = m.group(1)
    assert "await yieldTask()" in body, "buildCard must yield between canvas draw sections to stay <100ms on phone"
    assert "outCv.getContext('2d').drawImage" not in body, "buildCard must allocate exact finalH once instead of copying 1080x2400 canvas"


def test_done_report_shows_exact_total_immediately_and_batches_replay_wall():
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
    className: '',
    dataset: {},
    attrs: {},
    style: {},
    children: [],
    childNodes: [],
    open: false,
    _html: '',
    _text: '',
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    appendChild(c) {
      if (c && c.tagName === 'FRAGMENT') {
        c.childNodes.forEach(x => { this.children.push(x); this.childNodes.push(x); });
        c.childNodes = [];
        return c;
      }
      this.children.push(c); this.childNodes.push(c); return c;
    },
    prepend(c) { this.children.unshift(c); this.childNodes.unshift(c); },
    insertBefore(c) { this.children.unshift(c); this.childNodes.unshift(c); return c; },
    replaceChild(n, o) {
      const i = this.children.indexOf(o);
      if (i >= 0) { this.children[i] = n; this.childNodes[i] = n; }
      return o;
    },
    insertAdjacentHTML() {},
    removeChild(c) { this.children = this.children.filter(x => x !== c); },
    remove() {},
    addEventListener() {},
    closest() { return null; },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    querySelector(sel) {
      if (sel === '.bt>i') return { style: {} };
      if (sel === '.bv') return { innerHTML: '' };
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.wtile') return this.children.filter(c => c.className === 'wtile');
      return [];
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); },
    get childElementCount() { return this.children.length; },
  };
}

const byId = {};
const ids = ['groups', 'toplist', 'toppill', 'bars', 'chips', 'h_leaks', 'h_sites', 's_total',
  's_likely', 's_sites', 's_dm', 's_quote', 'band_price', 's_monthly', 's_sites_s',
  'band_total', 'band_totaltx', 'linkpill', 'dompill', 'linkcount', 'subline', 'feed',
  'gsearchsec', 'gstrip', 'gslead', 'galsosec', 'galead', 'gsites', 'gtop', 'shotgrid',
  'shotpill', 'siteshotgrids', 'herofaces', 'livewall', 'wallcount', 'wallsub', 'gcard', 'mile', 'reveal',
  'copyall', 'cardbtn', 'cardclose', 'cardpop', 'mailbtn', 'mailto', 'mailmsg', 'sharebtn',
  'exportdl', 'exportdiff', 'dlall', 'dldiff', 'exportload', 'exportcopy', 'exportbox',
  'exportpill', 'cmdcopy', 'scancmdpre', 'scancmd', 'csend', 'cin', 'askform', 'askinput',
  'askans', 'newscanbtn', 'scanhandle', 'scanaliases', 'optnocse', 'optnovar', 'scancancel',
  'scango', 'sessionssec', 'sesslist', 'sesspill', 'progwrap', 'progsteps', 'progtx',
  'statusbadge', 'live', 'livetx', 'foot', 'dmrow', 'clog', 'qr', 'toast',
  'megasec', 'megapill', 'megalist'];
ids.forEach(id => { byId[id] = makeEl('div'); });

const timeouts = [];
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent,
  CSS: { escape: s => s },
  performance: { now: () => 0 },
  requestAnimationFrame: () => 0,
  setTimeout: (fn, ms) => { timeouts.push(ms || 0); return timeouts.length; },
  clearTimeout: () => {},
  setInterval: () => 0,
  clearInterval: () => {},
  addEventListener: () => {},
  fetch: () => Promise.resolve({ json: () => Promise.resolve({}) }),
  EventSource: function() { ctx.__es = this; this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/s/whaleRep0001', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: {
    getElementById: id => byId[id] || null,
    createElement: tag => makeEl(tag),
    createDocumentFragment: () => makeEl('fragment'),
    addEventListener: () => {},
    querySelectorAll: () => [],
    body: makeEl('body'),
  },
};
ctx.window = ctx;
vm.runInNewContext(m[1], ctx);

const rep = {
  total: 10000, likely: 8800, possible: 1200, pages: 2500, direct_media: 7500,
  domains: [{ domain: 'site01.example', n: 10000, likely: 8800 }],
  aliases: ['janedoee'], phase: 'done', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 500,
};
ctx.setPhase('done');
ctx.applyReport(rep, { 'site01.example': [{ url: 'https://site01.example/a.jpg', kind: 'image', bucket: 'LIKELY' }] });
if (byId.h_leaks.textContent !== '10,000' || byId.h_sites.textContent !== '1') {
  console.error('Expected instant exact count on done report, got:', byId.h_leaks.textContent, byId.h_sites.textContent);
  process.exit(1);
}
const hdr = 'data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/';
const gimages = Array.from({ length: 24 }, (_, i) => ({ src: hdr + 'UNIQUE_' + i, host: 'site01.example' }));
ctx.applyAssets({ gimages, gallery: [], cse: [], grids: [], linkcards: [] });
const wallCount = byId.livewall.querySelectorAll('.wtile').length;
if (wallCount !== 20) {
  console.error('Expected 20 wall tiles batched synchronously on replay, got:', wallCount);
  process.exit(1);
}
// Fixed-slot replacement: adding a 21st tile replaces slot 0 in place without shifting tiles 1..19 (zero CLS)
const before = byId.livewall.querySelectorAll('.wtile').slice();
const extra = makeEl('div'); extra.className = 'wtile';
ctx.addWallTile(extra);
const after = byId.livewall.querySelectorAll('.wtile');
if (after.length !== 20 || after[0] !== extra) {
  console.error('Expected slot 0 replaced in place, len=', after.length);
  process.exit(1);
}
for (let i = 1; i < 20; i++) {
  if (after[i] !== before[i]) {
    console.error('Tile shifted at index', i);
    process.exit(1);
  }
}
// Phone: only the first 6 tiles are on screen, so every new tile must land there
ctx.matchMedia = () => ({ matches: true });
for (let i = 0; i < 20; i++) {
  const t = makeEl('div'); t.className = 'wtile';
  ctx.addWallTile(t);
  const tiles = byId.livewall.querySelectorAll('.wtile');
  if (tiles.indexOf(t) >= 6 || tiles.indexOf(t) < 0 || new Set(tiles).size !== 20) {
    console.error('Phone tile landed off screen or a tile was duplicated, slot', tiles.indexOf(t));
    process.exit(1);
  }
}
// A reconnect that resends no snapshot must still clear the "reconnecting" badge
const es = ctx.__es;
byId.statusbadge.textContent = '● 10 likely';
es.onerror(); es.onerror(); es.onopen();
if (byId.statusbadge.textContent !== '● 10 likely') {
  console.error('Badge stuck after reconnect:', byId.statusbadge.textContent);
  process.exit(1);
}
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"page perf guard failed:\n{r.stderr or r.stdout}"
