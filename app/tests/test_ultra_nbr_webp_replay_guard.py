"""Guard tests (NBR): WebP thumbnails on /asset, /media, and CSE gimages + /media ETag/304 + bounded replay."""
import base64
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
from PIL import Image, features as pil_features

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _make_jpg(w=600, h=450, color=(180, 90, 60)):
    im = Image.new("RGB", (w, h), color)
    px = im.load()
    for y in range(0, h, 8):
        for x in range(0, w, 8):
            px[x, y] = ((color[0] + x) % 255, (color[1] + y) % 255, (color[2] + x + y) % 255)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _start_ultra(root):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1)
            return proc, port, base
        except OSError:
            time.sleep(0.05)
    proc.kill()
    proc.wait()
    pytest.fail("ultra did not start")


def test_asset_serves_webp_when_accepted_with_vary_and_distinct_etag(tmp_path):
    """Fails on base: /asset always serves JPEG even when client sends Accept: image/webp."""
    if not pil_features.check("webp"):
        pytest.skip("Pillow WebP support unavailable")
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "sample.jpg").write_bytes(_make_jpg(900, 600))
    proc, _port, base = _start_ultra(root)
    try:
        req_webp = urllib.request.Request(
            f"{base}/asset?p=sample.jpg&w=520",
            headers={"Accept": "image/avif,image/webp,image/png,*/*;q=0.8"},
        )
        with urllib.request.urlopen(req_webp, timeout=5) as r:
            assert r.headers.get("Content-Type") == "image/webp"
            assert "accept" in (r.headers.get("Vary") or "").lower()
            etag_webp = r.headers.get("ETag")
            webp_bytes = r.read()
            assert webp_bytes[:4] == b"RIFF" and webp_bytes[8:12] == b"WEBP"

        req_jpg = urllib.request.Request(
            f"{base}/asset?p=sample.jpg&w=520",
            headers={"Accept": "image/jpeg,*/*;q=0.8"},
        )
        with urllib.request.urlopen(req_jpg, timeout=5) as r:
            assert r.headers.get("Content-Type") == "image/jpeg"
            etag_jpg = r.headers.get("ETag")
            jpg_bytes = r.read()
            assert len(webp_bytes) < len(jpg_bytes)
            assert etag_webp != etag_jpg

        # 304 on matching WebP ETag
        req304 = urllib.request.Request(
            f"{base}/asset?p=sample.jpg&w=520",
            headers={"Accept": "image/webp,*/*", "If-None-Match": etag_webp},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req304, timeout=5)
        assert exc.value.code == 304
    finally:
        proc.kill()
        proc.wait()


def test_media_and_cse_thumbs_reencode_to_webp_and_media_supports_304(tmp_path):
    """Fails on base: _thumb_from_bytes ignores accept_webp, _load_cse_thumbs keeps JPEG, /media sends no ETag/304."""
    if not pil_features.check("webp"):
        pytest.skip("Pillow WebP support unavailable")
    sys.path.insert(0, ULTRA)
    try:
        import live_stream_site as L
    finally:
        sys.path.pop(0)

    raw_jpg = _make_jpg(600, 800)
    ct_j, b_j = L._thumb_from_bytes(raw_jpg, "image/jpeg", 280, accept_webp=False)
    ct_w, b_w = L._thumb_from_bytes(raw_jpg, "image/jpeg", 280, accept_webp=True)
    assert ct_j == "image/jpeg" and ct_w == "image/webp"
    assert len(b_w) < len(b_j)

    # CSE thumbs re-encode valid JPEG data URIs to smaller WebP while preserving invalid/tiny test fixtures
    root = tmp_path / "ultra_cse"
    (root / "webscans").mkdir(parents=True)
    b64_jpg = "data:image/jpeg;base64," + base64.b64encode(_make_jpg(220, 260)).decode("ascii")
    (root / "webscans" / "webscan_t.cse.json").write_text(json.dumps({
        "img_meta": [
            {"data": b64_jpg, "host": "site01.example", "title": "real"},
            {"data": "data:image/jpeg;base64,/9j/4AAQ", "host": "site02.example", "title": "tiny"},
        ]
    }), encoding="utf-8")
    old_here = L.HERE
    L.HERE = str(root)
    try:
        thumbs = L._load_cse_thumbs("webscans/webscan_t")
        assert len(thumbs) == 2
        assert thumbs[0]["src"].startswith("data:image/webp;base64,")
        assert len(thumbs[0]["src"]) < len(b64_jpg)
        assert thumbs[1]["src"] == "data:image/jpeg;base64,/9j/4AAQ"
    finally:
        L.HERE = old_here


def test_finished_report_replay_caps_remote_media_fetches_and_pauses_when_hidden():
    """Fails on base: pumpWall downloads all 2,000 /media URLs on finished reports and ignores document.hidden."""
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
    dataset: {}, attrs: {}, style: {}, children: [], open: false, hidden: false,
    _html: '', _text: '',
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children[0] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k === 'src' ? this.src : this.attrs[k]; },
    appendChild(c) { this.children.push(c); return c; },
    insertBefore(c) { this.children.unshift(c); return c; },
    replaceChild(n, o) { const i = this.children.indexOf(o); if (i >= 0) this.children[i] = n; return o; },
    insertAdjacentHTML() {}, removeChild(c) { this.children = this.children.filter(x => x !== c); },
    remove() {}, addEventListener() {}, closest() { return null; },
    classList: {
      add(...a) { a.forEach(x => cls.add(x)); },
      remove(...a) { a.forEach(x => cls.delete(x)); },
      toggle(x, f) { if (f === undefined) { if (cls.has(x)) cls.delete(x); else cls.add(x); } else if (f) cls.add(x); else cls.delete(x); },
      contains(x) { return cls.has(x); },
    },
    querySelector(sel) {
      if (sel === '.fill') return this._fill || (this._fill = { style: {} });
      return this.querySelectorAll(sel)[0] || null;
    },
    querySelectorAll(sel) {
      if (sel === '.wtile') return this.children.filter(c => c.classList.contains('wtile'));
      if (sel === '.gspanel') return this.children.filter(c => c.classList.contains('gspanel'));
      if (sel === '.gspanel:not(.cseshot)') return this.children.filter(c => c.classList.contains('gspanel') && !c.classList.contains('cseshot'));
      if (sel.startsWith('.gspanel[data-host="')) {
        const h = sel.slice('.gspanel[data-host="'.length, -2);
        return this.children.filter(c => c.attrs['data-host'] === h);
      }
      return [];
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      this.children.length = 0;
      if (this._html.includes('class="gspanel')) {
        const p = makeEl('div'); p.className = 'gspanel gsmob';
        this.children.push(p);
      }
    },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
  };
}

const byId = {};
const timers = [];
const mediaSrcs = [];
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
  performance: { now: () => 0 }, requestAnimationFrame: () => 0,
  setTimeout: (fn, ms) => { timers.push({ fn, ms: ms || 0, done: false }); return timers.length; },
  clearTimeout: id => { if (id && timers[id - 1]) timers[id - 1].done = true; },
  setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }),
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  Image: function() {
    const im = makeEl('img');
    Object.defineProperty(im, 'src', {
      get() { return this._src || ''; },
      set(v) {
        this._src = String(v);
        mediaSrcs.push(this._src);
        if (this.onload) this.onload();
      },
    });
    return im;
  },
  location: { pathname: '/s/whaleRep0001', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090' },
  history: { pushState: () => {} },
  document: {
    hidden: false,
    getElementById: id => byId[id] || (byId[id] = makeEl('div')),
    createElement: tag => makeEl(tag),
    createDocumentFragment: () => makeEl('frag'),
    addEventListener: () => {}, querySelectorAll: () => [], body: makeEl('body'),
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(m[1], ctx);

ctx.setPhase('done');
vm.runInContext('REPLAY = true;', ctx);
for (let i = 0; i < 600; i++) {
  ctx.pushWall({ domain: `site${String((i % 20) + 1).padStart(2, '0')}.example`, url: `https://site01.example/m/${i}.jpg`, kind: 'image' });
}
let steps = 0;
while (steps++ < 1000) {
  const next = timers.find(t => !t.done);
  if (!next) break;
  next.done = true;
  next.fn();
}
if (mediaSrcs.length > 260) {
  console.error('Finished-report replay did not cap /media fetches:', mediaSrcs.length);
  process.exit(1);
}
if (mediaSrcs.length < 180) {
  console.error('Finished-report replay loaded too few images for 18 panels:', mediaSrcs.length);
  process.exit(1);
}
if (mediaSrcs.some(u => !u.includes('&w=280'))) {
  console.error('Expected right-sized &w=280 on /media wall requests, got:', mediaSrcs[0]);
  process.exit(1);
}
// Hidden tab must pause live/replay pumpWall fetches
ctx.document.hidden = true;
const beforeHidden = mediaSrcs.length;
ctx.setPhase('scanning');
ctx.pushWall({ domain: 'site01.example', url: 'https://site01.example/m/hidden.jpg', kind: 'image' });
while (timers.some(t => !t.done)) {
  const next = timers.find(t => !t.done);
  next.done = true;
  next.fn();
}
if (mediaSrcs.length !== beforeHidden) {
  console.error('pumpWall fetched /media while document.hidden=true:', mediaSrcs.length - beforeHidden);
  process.exit(1);
}
"""
    r = subprocess.run([node, "-e", script, os.path.join(ULTRA, "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr or r.stdout
