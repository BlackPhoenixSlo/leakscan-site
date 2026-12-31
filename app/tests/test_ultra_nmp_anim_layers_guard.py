"""Guard tests (NMP): 0 hidden/offscreen animations, no both/forwards layer-pinning traps, and no layout/paint keyframes."""
import os
import re
import shutil
import subprocess

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _page_css_and_js():
    src = open(os.path.join(ULTRA, "live_stream_site.py"), encoding="utf-8").read()
    m_css = re.search(r"<style>\n(.*?)\n</style>", src, re.S)
    m_js = re.search(r"<script>\n(.*?)\n</script>", src, re.S)
    assert m_css and m_js
    return m_css.group(1), m_js.group(1)


def test_css_has_no_layer_pinning_fill_modes_or_layout_paint_keyframes():
    """Fails on base: .wtile/.shot/.stamp/.scan use both/forwards pinning 140+ layers, and pulse/segslide/sweep animate box-shadow/left/top."""
    css, _ = _page_css_and_js()

    # Hidden tabs must disable all running animations
    assert "body.tab-hidden" in css and "animation:none!important" in css

    # Infinite dots and off-screen bar/progress transitions must be gated on visibility (.in-view)
    assert ".live.in-view" in css
    assert "#sessionssec.in-view" in css
    assert "#progwrap.in-view" in css
    assert "#bars.in-view .bar .bt i" in css
    assert "#stats.in-view .band .t i" in css

    # Keyframes must animate transform/opacity, never box-shadow, left, or top
    kf = {m.group(1): m.group(2) for m in re.finditer(r"@keyframes\s+([a-zA-Z0-9_-]+)\s*\{([^}]*(?:\{[^}]*\}[^}]*)*)\}", css)}
    for name in ("pulse", "sesspulse"):
        assert name in kf and "box-shadow" not in kf[name], f"@keyframes {name} repaints box-shadow: {kf.get(name)}"
    assert "segslide" in kf and "left:" not in kf["segslide"], f"@keyframes segslide triggers layout via left: {kf.get('segslide')}"
    assert "sweep" in kf and "top:" not in kf["sweep"], f"@keyframes sweep triggers layout via top: {kf.get('sweep')}"

    # One-shot entry animations must not pin compositor layers via both/forwards
    for pat in (r"animation:rise[^;}\n]*\bboth\b", r"animation:thunk[^;}\n]*\bboth\b", r"animation:sweep[^;}\n]*\bforwards\b"):
        assert not re.search(pat, css), f"layer-pinning animation fill-mode found: {pat}"


def test_js_toggles_tab_hidden_and_gates_offscreen_animations():
    """Fails on base: visibilitychange does not toggle body.tab-hidden and off-screen tiles/shots/rows animate anyway."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

function makeEl(tag, id) {
  const cls = new Set(), listeners = {};
  return {
    tagName: (tag || 'div').toUpperCase(), id: id || '', nodeType: 1,
    dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false,
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] || null; },
    appendChild(c) {
      if (c && c.tagName === 'FRAGMENT') { c.children.forEach(x => this.children.push(x)); c.children = []; return c; }
      this.children.push(c); return c;
    },
    insertBefore(c) {
      if (c && c.tagName === 'FRAGMENT') { c.children.slice().reverse().forEach(x => this.children.unshift(x)); c.children = []; return c; }
      this.children.unshift(c); return c;
    },
    replaceChild(n, o) { const i = this.children.indexOf(o); if (i >= 0) this.children[i] = n; return o; },
    insertAdjacentHTML() {}, removeChild(c) { this.children = this.children.filter(x => x !== c); },
    remove() {}, closest() { return null; },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    dispatch(t, ev) { (listeners[t] || []).forEach(fn => fn(ev || {})); },
    classList: {
      add(...a) { a.forEach(x => cls.add(x)); },
      remove(...a) { a.forEach(x => cls.delete(x)); },
      toggle(x, f) { f = f === undefined ? !cls.has(x) : f; f ? cls.add(x) : cls.delete(x); },
      contains(x) { return cls.has(x); },
    },
    querySelector() { return makeEl('span'); },
    querySelectorAll(sel) {
      if (sel === '.wtile') return this.children.filter(c => c.classList.contains('wtile'));
      if (sel === '.shot') return this.children.filter(c => c.classList.contains('shot'));
      return [];
    },
    innerHTML: '', textContent: '',
    get childElementCount() { return this.children.length; },
  };
}

const byId = {}, docListeners = {}, ioObs = [];
class FakeIO {
  constructor(cb) { this.cb = cb; this.targets = new Set(); ioObs.push(this); }
  observe(el) { this.targets.add(el); }
  unobserve(el) { this.targets.delete(el); }
  fire(el, isIntersecting) { this.cb([{ target: el, isIntersecting }]); }
}

const doc = {
  hidden: false, body: makeEl('body', 'body'),
  getElementById: id => byId[id] || (id.startsWith('__') ? null : (byId[id] = makeEl('div', id))),
  createElement: tag => makeEl(tag),
  createTextNode: s => ({ nodeType: 3, data: String(s) }),
  createDocumentFragment: () => makeEl('fragment'),
  addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
  querySelectorAll: () => [],
};
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  IntersectionObserver: FakeIO,
  performance: { now: () => 0 }, requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  addEventListener: () => {},
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }),
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/s/animTest01', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: doc,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

// 1. Tab hidden toggles body.tab-hidden
doc.hidden = true;
(docListeners.visibilitychange || []).forEach(fn => fn());
if (!doc.body.classList.contains('tab-hidden')) {
  console.error('Expected body.tab-hidden when document.hidden=true');
  process.exit(1);
}
doc.hidden = false;
(docListeners.visibilitychange || []).forEach(fn => fn());
if (doc.body.classList.contains('tab-hidden')) {
  console.error('Expected body.tab-hidden cleared when document.hidden=false');
  process.exit(1);
}

// 2. IntersectionObserver must observe #live and #shotgrid and toggle .in-view
const secIO = ioObs.find(o => o.targets.has(byId.live));
if (!secIO) { console.error('No IntersectionObserver registered for #live'); process.exit(1); }
secIO.fire(byId.live, true);
if (!byId.live.classList.contains('in-view')) { console.error('#live missing .in-view when intersecting'); process.exit(1); }
secIO.fire(byId.live, false);
if (byId.live.classList.contains('in-view')) { console.error('#live kept .in-view when off-screen'); process.exit(1); }

// 3. Off-screen #shotgrid and #feed must not attach entry animations (.an / .flash)
secIO.fire(byId.shotgrid, false);
ctx._flushShots([{ domain: 'site01.example', src: 'a.jpg' }]);
if (byId.shotgrid.children[0].classList.contains('an')) {
  console.error('Off-screen shot got .an animation class');
  process.exit(1);
}
secIO.fire(byId.feed, false);
ctx._flushFeed([{ domain: 'site01.example', url: 'https://site01.example/a', kind: 'image', bucket: 'LIKELY' }]);
if (byId.feed.children[0].classList.contains('flash')) {
  console.error('Off-screen feed row got .flash animation class');
  process.exit(1);
}

// 4. On-screen #shotgrid and #feed DO animate when visible
secIO.fire(byId.shotgrid, true);
ctx._flushShots([{ domain: 'site02.example', src: 'b.jpg' }]);
if (!byId.shotgrid.children[0].classList.contains('an')) {
  console.error('On-screen shot missing .an animation class');
  process.exit(1);
}

// 5. Wall tiles enter animated when their slot is on screen: the first ones, a replaced one, and on phones the one moved down
const wall = byId.livewall, tileIO = ioObs.find(o => o !== secIO), tile = () => { const t = makeEl('div'); t.className = 'wtile'; return t; };
const bad = msg => { console.error(msg); process.exit(1); };
secIO.fire(wall, false);
const hiddenTile = tile(); ctx.addWallTile(hiddenTile);
if (hiddenTile.classList.contains('an')) bad('Off-screen wall tile animates');
secIO.fire(wall, true);
for (let i = 0; i < 19; i++) { const t = tile(); ctx.addWallTile(t); if (!t.classList.contains('an')) bad('First wall tiles enter without animation'); }
wall.children.forEach(t => { t.classList.remove('an'); tileIO.fire(t, true); });
ctx.matchMedia = () => ({ matches: true });
const first = wall.children[0], fresh = tile(); ctx.addWallTile(fresh);
if (!fresh.classList.contains('an') || !first.classList.contains('an')) bad('Phone: new or moved wall tile enters without animation');
const second = wall.children[1]; tileIO.fire(wall.children[7], false); ctx.addWallTile(tile());
if (second.classList.contains('an')) bad('Tile moved off screen animates');

// 6. A big batch flashes only the rows the feed box can show
secIO.fire(byId.feed, true); byId.feed.children = [];
ctx._flushFeed(Array.from({ length: 60 }, (_, i) => ({ domain: 'site01.example', url: 'https://site01.example/' + i, kind: 'image' })));
if (byId.feed.children.filter(r => r.classList.contains('flash')).length !== 8 || !byId.feed.children[0].classList.contains('flash')) bad('Feed flashes rows nobody can see');
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
