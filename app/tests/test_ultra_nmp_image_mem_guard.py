"""Guard tests (NMP): bounded decoded image memory, <=2x hero avatars, lazy panel hydration, card blob release, sharp reveal."""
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


def test_gsthumb_reserves_aspect_ratio_and_card_releases_blob():
    """Fails on base: .gsthumb has no aspect-ratio and closing #cardpop keeps the 9 MB cardimg blob decoded."""
    css, js = _page_css_and_js()
    assert re.search(r"\.gsthumb\{[^}]*aspect-ratio\s*:\s*3/4", css), ".gsthumb must reserve aspect-ratio:3/4 for lazy hydration"
    assert re.search(r"\.gsthumb img\{[^}]*height\s*:\s*100%", css), ".gsthumb img must fill reserved 3:4 box"
    assert "_replayDone.push({ev,im})" not in js, "_replayDone must not retain HTMLImageElement objects"
    assert "createImageBitmap(" in js and ".close()" in js, "preview resize must use createImageBitmap + close() to avoid cc/image_memory leaks"
    assert "URL.revokeObjectURL" in js and "removeAttribute('src')" in js


def test_hero_downscale_panel_hydration_blur_preview_reveal_and_card_release():
    """Fails on base: 220x260 hero avatars exceed 2x, off-screen panels decode eagerly, wall paints full 360x480 while blurred, and _hidePop leaks cardimg."""
    node = shutil.which("node")
    assert node, "node required"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

const canvasDraws = [];
function makeEl(tag, id) {
  const cls = new Set(), listeners = {};
  const el = {
    tagName: (tag || 'div').toUpperCase(), id: id || '', nodeType: 1,
    dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false,
    _src: '', _html: '', _text: '', width: 0, height: 0, _rect: { top: 10, bottom: 200, left: 0, right: 200, width: 200, height: 190 },
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    get src() { return this._src; },
    set src(v) {
      this._src = String(v);
      this.attrs.src = this._src;
      if (this.tagName === 'IMG') {
        this.complete = true;
        if (!this.naturalWidth) {
          this.naturalWidth = this._src.startsWith('data:image/jpeg;base64,HERO') ? 220 : 360;
          this.naturalHeight = this._src.startsWith('data:image/jpeg;base64,HERO') ? 260 : 480;
        }
        if (this.onload) this.onload();
      }
    },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'src') this._src = String(v); },
    getAttribute(k) { return k === 'src' ? (this._src || null) : (k in this.attrs ? this.attrs[k] : null); },
    removeAttribute(k) { delete this.attrs[k]; if (k === 'src') this._src = ''; },
    getBoundingClientRect() { return this._rect; },
    getContext(kind) {
      if (this.tagName !== 'CANVAS' || kind !== '2d') return null;
      const self = this;
      return {
        clearRect() {},
        drawImage(im, dx, dy, dw, dh) { canvasDraws.push({ w: self.width, h: self.height, src: im.src, dx, dy, dw, dh }); },
      };
    },
    toDataURL(mime) { return `data:${mime || 'image/webp'};base64,FIT_${this.width}x${this.height}`; },
    appendChild(c) {
      if (c && c.tagName === 'FRAGMENT') { c.children.forEach(x => this.children.push(x)); c.children = []; return c; }
      this.children.push(c); return c;
    },
    insertBefore(c) { this.children.unshift(c); return c; },
    replaceChild(n, o) { const i = this.children.indexOf(o); if (i >= 0) this.children[i] = n; return o; },
    insertAdjacentHTML() {}, removeChild(c) { this.children = this.children.filter(x => x !== c); },
    remove() {}, closest() { return null; },
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    dispatch(t, ev) { (listeners[t] || []).forEach(fn => fn(ev || {})); },
    classList: {
      add(...a) { a.forEach(x => cls.add(x)); },
      remove(...a) { a.forEach(x => cls.delete(x)); },
      toggle(x, f) { f = f === undefined ? !cls.has(x) : f; f ? cls.add(x) : cls.delete(x); return cls.has(x); },
      contains(x) { return cls.has(x); },
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = n => {
        for (const c of n.children || []) {
          if (sel === '.hf' && c.classList.contains('hf')) out.push(c);
          else if (sel === '.hfmore' && c.classList.contains('hfmore')) out.push(c);
          else if (sel === '.wtile' && c.classList.contains('wtile')) out.push(c);
          else if (sel === '.gspanel' && c.classList.contains('gspanel')) out.push(c);
          else if (sel === 'img' && c.tagName === 'IMG') out.push(c);
          else if (sel === 'img[data-src]' && c.tagName === 'IMG' && c.dataset.src) out.push(c);
          else if (sel === 'img[data-full]' && c.tagName === 'IMG' && c.dataset.full) out.push(c);
          else if (sel === '#livewall .wtile img[data-full]' && c.tagName === 'IMG' && c.dataset.full) out.push(c);
          else if (sel === '#siteshotgrids .gspanel img[data-src]' && c.tagName === 'IMG' && c.dataset.src) out.push(c);
          else if (sel === '#livewall .wtile img' && c.tagName === 'IMG') out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    },
    get firstElementChild() { return this.children[0] || null; },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      this.children = [];
      if (this._html.includes('class="gspanel')) {
        const p = makeEl('div'); p.className = 'gspanel gsmob';
        p._rect = { top: 0, bottom: 940, left: 0, right: 385, width: 385, height: 940 };
        const re = /<img\b([^>]*)>/g; let mm, idx = 0;
        while ((mm = re.exec(this._html))) {
          const im = makeEl('img'), attrs = mm[1];
          const ds = attrs.match(/data-src="([^"]+)"/);
          const sr = attrs.match(/(?:^|\s)src="([^"]+)"/);
          if (ds) im.dataset.src = ds[1];
          if (sr) im.src = sr[1];
          // First 6 tiles visible inside 940px panel, last 6 clipped below 940px
          im._rect = { top: idx < 6 ? 200 + idx * 100 : 1050 + idx * 100, bottom: idx < 6 ? 380 + idx * 100 : 1230 + idx * 100, left: 10, right: 170, width: 160, height: 180 };
          p.appendChild(im); idx++;
        }
        this.children.push(p);
      }
    },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
    get childElementCount() { return this.children.length; },
  };
  return el;
}

const byId = {}, ioList = [], revoked = [], timers = [], fetchCalls = [];
let closedBitmaps = 0, blobSeq = 0;
class FakeIO {
  constructor(cb, opts) { this.cb = cb; this.opts = opts || {}; this.targets = new Set(); ioList.push(this); }
  observe(el) { this.targets.add(el); }
  unobserve(el) { this.targets.delete(el); }
  disconnect() { this.targets.clear(); }
  fire(el, isIntersecting) { this.cb([{ target: el, isIntersecting }]); }
}
const rootDoc = makeEl('document');
const doc = {
  hidden: false, body: makeEl('body', 'body'),
  getElementById: id => byId[id] || (id.startsWith('__') ? null : (byId[id] = makeEl('div', id))),
  createElement: tag => makeEl(tag),
  createTextNode: s => ({ nodeType: 3, data: String(s) }),
  createDocumentFragment: () => makeEl('fragment'),
  addEventListener: () => {},
  querySelectorAll: sel => {
    if (sel.startsWith('#livewall')) return byId.livewall ? byId.livewall.querySelectorAll(sel) : [];
    if (sel.startsWith('#siteshotgrids')) return byId.siteshotgrids ? byId.siteshotgrids.querySelectorAll(sel) : [];
    return [];
  },
};
const FakeURL = Object.assign(function(u) { return new URL(u); }, {
  revokeObjectURL: u => revoked.push(u),
  createObjectURL: bl => `blob:cached-${++blobSeq}:${bl && bl.url || ''}`,
});
const ctx = {
  URL: FakeURL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s }, devicePixelRatio: 2,
  IntersectionObserver: FakeIO,
  Image: function() { return makeEl('img'); },
  performance: { now: () => 0 }, requestAnimationFrame: () => 0, cancelAnimationFrame: () => {},
  setTimeout: (fn, ms) => { timers.push({ fn, ms: ms || 0, done: false }); return timers.length; },
  clearTimeout: id => { if (id && timers[id - 1]) timers[id - 1].done = true; },
  setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
  fetch: (u, opts) => {
    const s = String(u);
    fetchCalls.push({ url: s, accept: (opts && opts.headers && opts.headers.Accept) || '' });
    if (s.includes('FAIL404')) return Promise.resolve({ ok: false, status: 404, blob: () => Promise.resolve(null) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), blob: () => Promise.resolve({ url: s }) });
  },
  createImageBitmap: (bl, opts) => {
    if (bl && String(bl.url).includes('BADBMP')) return Promise.reject(new Error('decode failed'));
    const isHero = bl && String(bl.url).includes('HERO');
    const w = (opts && opts.resizeWidth) ? opts.resizeWidth : (isHero ? 220 : 360);
    const h = (opts && opts.resizeWidth) ? Math.round(w * 480 / 360) : (isHero ? 260 : 480);
    return Promise.resolve({ width: w, height: h, src: bl && bl.url, close() { closedBitmaps++; } });
  },
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  location: { pathname: '/s/memTest01', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: doc,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

function fail(msg) { console.error(msg); process.exit(1); }

(async () => {
const flushMicro = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };

// 1. Hero faces: 220x260 CSE avatar must be downscaled to 96x96 on 2x retina (<= 2x) via createImageBitmap + close()
vm.runInContext(`_lastAssets = { gimages: [{ src: 'data:image/jpeg;base64,HERO01', host: 'a.example' }], gallery: [] };`, ctx);
ctx.renderHeroFaces();
await flushMicro();
const hfImg = byId.herofaces.querySelector('img');
if (!hfImg || !hfImg.src.includes('FIT_96x96')) {
  fail('Hero avatar was not downscaled to 96x96 @2x: ' + (hfImg && hfImg.src));
}

// 2. Wall tile while blurred uses compact 80px preview via createImageBitmap + dataset.full; clicking tile or Reveal restores dataset.full
ctx.setPhase('done');
vm.runInContext('REPLAY = true;', ctx);
ctx.pushWall({ domain: 'site01.example', url: 'https://site01.example/m/1.jpg', kind: 'image' });
for (const t of timers) { if (!t.done) { t.done = true; t.fn(); } }
await flushMicro();
const wTile = byId.livewall.querySelector('.wtile');
const wImg = wTile && wTile.querySelector('img');
if (!wImg) fail('Wall tile img missing');
if (!wImg.dataset.full || !wImg.dataset.full.includes('/media?u=')) fail('Wall tile missing dataset.full: ' + JSON.stringify(wImg.dataset));
if (!wImg.src.includes('FIT_80x')) fail('Blurred wall tile did not use compact 80px preview: ' + wImg.src);
if (closedBitmaps < 2) fail('Expected createImageBitmap.close() called to free decoded bitmaps, got: ' + closedBitmaps);

// Clicking the tile reveals full-res sharp image from cached blob (0 extra /media requests, WebP Accept requested)
const mediaCall = fetchCalls.find(c => c.url.includes('/media?u='));
if (!mediaCall || !mediaCall.accept.includes('image/webp')) fail('fetch did not request image/webp: ' + JSON.stringify(mediaCall));
const fetchesBeforeReveal = fetchCalls.length;
wTile.onclick();
if (!wImg.src.startsWith('blob:cached-') || !wImg.src.includes('/media?u=')) fail('Clicking wall tile did not restore cached full-res blob src: ' + wImg.src);
if (fetchCalls.length !== fetchesBeforeReveal) fail('Clicking wall tile triggered extra network fetch');

// 3. Site shot panels render data-src lazily, hydrate only unclipped visible tiles, and dehydrate offscreen
const tiles12 = Array.from({ length: 12 }, (_, i) => ({ src: `/media?u=https%3A%2F%2Fs.example%2F${i}.jpg&w=360`, host: 's.example', page: 'https://s.example/p' }));
const html = ctx.gMasonryPanel('janedoee s', tiles12, 'janedoee');
if (html.includes(' src="/media')) fail('gMasonryPanel set eager src instead of data-src');
ctx._addPanel(doc.getElementById('siteshotgrids'), html, 'data-host', 's.example');
const panel = byId.siteshotgrids.querySelector('.gspanel');
const panIO = ioList.find(o => o.targets.has(panel));
if (!panIO) fail('gspanel was not registered with panel IntersectionObserver');
const pImgs = panel.querySelectorAll('img');
if (pImgs.some(im => im.src)) fail('Off-screen gspanel hydrated imgs before intersecting');

panIO.fire(panel, true);
await flushMicro();
const hydratedCount = pImgs.filter(im => im.src).length;
if (hydratedCount !== 6) fail('Expected only 6 unclipped tiles hydrated inside 940px panel, got ' + hydratedCount);

// Toggling Reveal restores full-res src on hydrated panel images from cached blob (0 extra fetches)
const fetchesBeforePanelReveal = fetchCalls.length;
byId.reveal.checked = true;
byId.reveal.dispatch('change', { target: byId.reveal });
if (!pImgs[0].src.startsWith('blob:cached-') && !pImgs[0].src.startsWith('/media?u=')) fail('Reveal did not restore full-res src on visible panel tile: ' + pImgs[0].src);
if (fetchCalls.length !== fetchesBeforePanelReveal) fail('Reveal triggered extra network fetch on cached panel tile');

// Scrolling away dehydrates panel images
panIO.fire(panel, false);
if (pImgs.some(im => im.src)) fail('Off-screen gspanel failed to dehydrate images');

// 4. Closing #cardpop releases blob URL and clears #cardimg src
ctx.showCardPop('blob:card-test-9mb', 'card.png');
if (byId.cardimg.src !== 'blob:card-test-9mb') fail('showCardPop did not set cardimg.src');
byId.cardclose.onclick();
if (byId.cardimg.src) fail('_hidePop did not clear cardimg.src: ' + byId.cardimg.src);
if (!revoked.includes('blob:card-test-9mb')) fail('_hidePop did not revoke card blob URL: ' + JSON.stringify(revoked));

// 5. HTTP 404 never triggers a second request via img.src; createImageBitmap failure still falls back cleanly; top crop matches object-position
if (canvasDraws.some(d => d.dy !== 0)) fail('Blurred/hero preview must crop from top (dy=0): ' + JSON.stringify(canvasDraws));
byId.reveal.checked = false;
byId.reveal.dispatch('change', { target: byId.reveal });
const im404 = makeEl('img');
ctx._setBlur(im404, '/media?u=FAIL404&w=360');
await flushMicro();
if (im404.src) fail('HTTP 404 in _setBlur must not set img.src (would double-fetch): ' + im404.src);

const imBadBmp = makeEl('img');
ctx._setBlur(imBadBmp, '/media?u=BADBMP&w=360');
await flushMicro();
if (imBadBmp.src !== '/media?u=BADBMP&w=360') fail('createImageBitmap rejection in _setBlur must fall back to img.src: ' + imBadBmp.src);

vm.runInContext(`_lastAssets = { gimages: [{ src: 'data:image/jpeg;base64,HERO_BADBMP', host: 'b.example' }], gallery: [] };`, ctx);
ctx.renderHeroFaces();
await flushMicro();
const heroImgs = byId.herofaces.querySelectorAll('img');
if (!heroImgs.some(im => im.src === 'data:image/jpeg;base64,HERO_BADBMP')) fail('createImageBitmap rejection in renderHeroFaces must fall back to req src');
})().catch(e => { console.error(e); process.exit(1); });
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
