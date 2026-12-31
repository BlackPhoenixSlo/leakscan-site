"""Regression tests (NRT BUG): unchanged open groups don't refetch on other domains' updates, and setNum never spawns competing rAF loops."""
import json
import os
import shutil
import subprocess
import sys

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

function makeEl(tag) {
  const cls = new Set(), listeners = {};
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false,
    _html: '', _text: '',
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    appendChild(c) {
      if (c && c.tagName === 'FRAGMENT') { c.childNodes.forEach(x => { this.children.push(x); this.childNodes.push(x); }); c.childNodes = []; return c; }
      this.children.push(c); this.childNodes.push(c); return c;
    },
    insertBefore(c) { this.children.unshift(c); this.childNodes.unshift(c); return c; },
    removeChild(c) { this.children = this.children.filter(x => x !== c); },
    insertAdjacentHTML() {}, remove() {}, closest() { return null; },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    fire(t, e) { (listeners[t] || []).forEach(fn => fn(e || {})); },
    classList: {
      add(...a) { a.forEach(x => cls.add(x)); },
      remove(...a) { a.forEach(x => cls.delete(x)); },
      toggle(x, f) { f = f === undefined ? !cls.has(x) : f; f ? cls.add(x) : cls.delete(x); },
      contains(x) { return cls.has(x); },
    },
    querySelector(sel) {
      if (sel === '[data-ul]') return this._ul || (this._ul = makeEl('ul'));
      if (sel === '[data-n]') return this._n || (this._n = makeEl('span'));
      if (sel === '.bt>i') return this._bi || (this._bi = makeEl('i'));
      if (sel === '.bv') return this._bv || (this._bv = makeEl('span'));
      if (sel.startsWith('details[data-dom="')) {
        const d = sel.slice('details[data-dom="'.length, -2);
        return this.children.find(c => c.attrs['data-dom'] === d) || null;
      }
      if (sel.startsWith('li[data-dom="')) {
        const d = sel.slice('li[data-dom="'.length, -2);
        return this.children.find(c => c.attrs['data-dom'] === d) || null;
      }
      if (sel === 'a') return this.children.find(c => c.tagName === 'LI' && c.children.some(x => x.tagName === 'A')) || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'li[data-status]') return this.children.filter(c => 'data-status' in c.attrs);
      return [];
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); },
    get childElementCount() { return this.children.length; },
  };
  return el;
}

const byId = {};
let nowMs = 1000;
const rafQ = [];
const fetches = [];
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  performance: { now: () => nowMs },
  requestAnimationFrame: fn => { rafQ.push(fn); return rafQ.length; },
  cancelAnimationFrame: () => {},
  setTimeout: () => 0, clearTimeout: () => {},
  setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
  fetch: u => {
    fetches.push(String(u));
    return Promise.resolve({
      ok: true, status: 200,
      json: () => Promise.resolve({
        domain: 'site01.example',
        links: Array.from({ length: 20 }, (_, i) => ({ url: `https://site01.example/m/${i}.jpg`, kind: 'image', bucket: 'LIKELY' })),
      }),
    });
  },
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/s/testSlug001', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: {
    hidden: false, body: makeEl('body'),
    getElementById: id => byId[id] || (byId[id] = makeEl('div')),
    createElement: makeEl, createDocumentFragment: () => makeEl('fragment'),
    addEventListener: () => {}, querySelectorAll: () => [],
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);
(async () => { BODY })().catch(e => { console.error(e); process.exit(1); });
"""
    r = subprocess.run(
        [node, "-e", harness.replace("BODY", body), os.path.join(ULTRA, "live_stream_site.py")],
        capture_output=True, text=True, timeout=15,
    )
    assert r.returncode == 0, r.stderr or r.stdout


def test_open_group_not_refetched_when_only_other_domain_grows():
    """Fails on base: applyReport invalidates ALL <details> groups whenever rep.total changes."""
    _run_node(r"""
const mkRep = (n1, n2) => ({
  total: n1 + n2, likely: n1 + n2, possible: 0, pages: 0, direct_media: n1 + n2,
  domains: [{ domain: 'site01.example', n: n1 }, { domain: 'site02.example', n: n2 }],
  aliases: ['janedoee'], phase: 'scanning', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
});
const prev1 = Array.from({ length: 4 }, (_, i) => ({ url: `https://site01.example/m/${i}.jpg`, kind: 'image', bucket: 'LIKELY' }));
const prev2 = Array.from({ length: 4 }, (_, i) => ({ url: `https://site02.example/m/${i}.jpg`, kind: 'image', bucket: 'LIKELY' }));

ctx.applyReport(mkRep(20, 10), { 'site01.example': prev1, 'site02.example': prev2 });
const det = byId.groups.querySelector('details[data-dom="site01.example"]');
det.open = true;
det.fire('toggle');
await new Promise(r => setImmediate(r));
await new Promise(r => setImmediate(r));

const before = fetches.filter(u => u.includes('/api/domain-links')).length;
if (before !== 1) { console.error('expected 1 initial domain-links fetch, got', before); process.exit(1); }

// site02 grows 10 -> 110 over 5 bursts; site01 stays at 20 with identical preview URLs -> 0 refetches!
for (let k = 1; k <= 5; k++) {
  ctx.applyReport(mkRep(20, 10 + k * 20), { 'site01.example': prev1, 'site02.example': prev2 });
  await new Promise(r => setImmediate(r));
}
const after = fetches.filter(u => u.includes('/api/domain-links')).length;
if (after !== 1) {
  console.error('unchanged open group refetched on other domain updates:', after - before, 'extra polls');
  process.exit(1);
}
""")


def test_open_group_refetches_when_a_link_is_swapped_at_the_same_count(tmp_path):
    """The preview holds 4 links per site, so a swap further down must show in the site's own signature."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    r = subprocess.run([sys.executable, "-c", """
import json, live_stream_site as L
def rep(urls):
    r = L._empty_report()
    r.update(total=len(urls), domains=[{"domain": "site01.example", "n": len(urls)}],
             by_domain={"site01.example": [{"url": u, "kind": "image"} for u in urls]})
    return r
hub, out, urls = L.Hub(), [], [f"https://site01.example/m/{i}.jpg" for i in range(20)]
for u in (urls, list(urls), urls[:15] + ["https://site01.example/m/new.jpg"] + urls[16:]):
    hub.set_report(rep(u), [])
    s = hub.snapshot(slim=True)
    out.append([s["report"], s["by_domain"]])
print(json.dumps(out))
"""], cwd=root, capture_output=True, text=True, timeout=20,
                       env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "0"})
    assert r.returncode == 0, r.stderr
    snaps = json.loads(r.stdout.strip().splitlines()[-1])
    assert snaps[0][1] == snaps[2][1], "the swap must be outside the preview"
    _run_node("const S = " + json.dumps(snaps) + r""";
S.forEach(s => { s[0].phase = 'scanning'; });
ctx.applyReport(...S[0]);
const det = byId.groups.querySelector('details[data-dom="site01.example"]');
det.open = true; det.fire('toggle');
const tick = () => new Promise(r => setImmediate(r));
const n = () => fetches.filter(u => u.includes('/api/domain-links')).length;
await tick(); await tick();
ctx.applyReport(...S[1]); await tick(); await tick();
if (n() !== 1) { console.error('unchanged group fetched again:', n()); process.exit(1); }
ctx.applyReport(...S[2]); await tick(); await tick();
if (n() !== 2) { console.error('swapped link not noticed, fetches:', n()); process.exit(1); }
""")


def test_setnum_coalesces_into_single_raf_and_never_jumps_backwards():
    """Fails on base: repeated setNum calls spawn overlapping un-cancelled rAF loops per counter."""
    _run_node(r"""
const vals = [];
Object.defineProperty(ctx.document.getElementById('h_leaks'), 'textContent', {
  set(v) { vals.push(parseInt(String(v).replace(/[^0-9]/g, ''), 10) || 0); },
  get() { return String(vals[vals.length - 1] || 0); },
});

// Trigger 6 counters across 4 bursts
for (let b = 1; b <= 4; b++) {
  nowMs = 1000 + b * 100;
  ['h_leaks', 'h_sites', 's_total', 's_likely', 's_sites', 's_dm'].forEach(id => ctx.setNum(id, b * 100));
}
if (rafQ.length > 1) {
  console.error('setNum spawned overlapping rAF loops:', rafQ.length);
  process.exit(1);
}
// Step frames to completion and verify monotonic h_leaks
let steps = 0;
while (rafQ.length && steps < 20) {
  nowMs += 100;
  const fns = rafQ.splice(0, rafQ.length);
  if (fns.length > 1) { console.error('more than 1 rAF per frame:', fns.length); process.exit(1); }
  fns[0](nowMs);
  steps++;
}
for (let i = 1; i < vals.length; i++) {
  if (vals[i] < vals[i - 1]) {
    console.error('counter jumped backwards due to competing animations:', vals);
    process.exit(1);
  }
}
if (vals[vals.length - 1] !== 400) {
  console.error('counter did not reach final target 400:', vals[vals.length - 1]);
  process.exit(1);
}
""")
