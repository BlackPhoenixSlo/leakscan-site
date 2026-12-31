"""Guard tests (NBR): dead HTML/CSS/JS removal, split+minified immutable /static bundles, and >50% JS+CSS reduction."""
import gzip
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _start_ultra(root):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "SCAN_ENABLED": "0",
    }
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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


def _setup_demo_root(tmp_path):
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / "fixtures" / "demo.crawl.json", root / "webscans" / "webscan_demo.crawl.json")
    (root / "webscans" / "webscan_demo.mega.json").write_text("[]", encoding="utf-8")
    (root / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator", "prefix": "webscans/webscan_demo"}),
        encoding="utf-8",
    )
    return root


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=5) as r:
        wire = r.read()
        raw = gzip.decompress(wire) if r.headers.get("Content-Encoding") == "gzip" else wire
        return r.status, dict(r.headers), wire, raw


def _inline_jscss_bytes(html_text: str):
    css_parts = re.findall(r"<style\b[^>]*>(.*?)</style>", html_text, re.S | re.I)
    js_parts = []
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html_text, re.S | re.I):
        attrs, body = m.group(1), m.group(2)
        if 'id="__init"' in attrs or 'id="__assets"' in attrs or "src=" in attrs.lower():
            continue
        js_parts.append(body)
    raw = sum(len(s.encode("utf-8")) for s in css_parts + js_parts)
    gz = len(gzip.compress(("\n".join(css_parts + js_parts)).encode("utf-8"), 6)) if (css_parts or js_parts) else 0
    return raw, gz


def test_dead_html_css_js_removed_and_bundles_pass_node_check():
    """Fails on base: dead #googlesec HTML, .gsweb CSS, and cseToWall/shuffle JS are still shipped."""
    sys.path.insert(0, ULTRA)
    try:
        import live_stream_site as L
    finally:
        sys.path.pop(0)

    assert "id=googlesec" not in L.PAGE
    assert ".gsweb{" not in L.PAGE
    assert "function cseToWall" not in L.PAGE
    assert "function shuffle(" not in L.PAGE
    assert hasattr(L, "_build_static_bundles")

    bundles = L._build_static_bundles(L.PAGE.encode("utf-8"))
    js_files = {k: v for k, v in bundles["files"].items() if k.endswith(".js")}
    assert js_files, "expected split JS bundles"

    # Descendant pseudo-class combinators (e.g. 'body.phase-idle :is(...)') must preserve space before ':'
    assert L._minify_css("body.phase-idle :is(#stats,.ctabar){display: none;}") == "body.phase-idle :is(#stats,.ctabar){display:none}"
    landing_css = next(v["raw"].decode("utf-8") for k, v in bundles["files"].items() if k.startswith("landing.") and k.endswith(".css"))
    report_html = (bundles["boot_pre"] + b"{}" + bundles["boot_mid"]).decode("utf-8")
    assert "body.phase-idle :is(" in landing_css
    assert ".cardpop" in landing_css
    assert "body.revealed :is(" in report_html
    assert "function replayPool(" in report_html

    node = shutil.which("node")
    assert node, "node required"
    for key, entry in js_files.items():
        r = subprocess.run([node, "--check"], input=entry["raw"].decode("utf-8"), text=True, capture_output=True, timeout=10)
        assert r.returncode == 0, f"minified bundle {key} failed node --check:\n{r.stderr}"
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", report_html, re.S):
        if "application/json" in m.group(1):
            continue
        r = subprocess.run([node, "--check"], input=m.group(2), text=True, capture_output=True, timeout=10)
        assert r.returncode == 0, f"inline report JS failed node --check:\n{r.stderr}"


def test_static_bundles_split_cached_immutable_and_cut_jscss_over_half(tmp_path):
    """Fails on base: / and /s/<slug> inline all 132 KB / 42.4 KB JS+CSS with no /static immutable bundles."""
    root = _setup_demo_root(tmp_path)
    proc, _port, base = _start_ultra(root)
    try:
        # 1. Landing page ships only combined landing CSS + landing JS (2 static files)
        _, hdr_home, _, raw_home = _get(base + "/", {"Accept-Encoding": "gzip"})
        assert hdr_home.get("Content-Encoding") == "gzip"
        home = raw_home.decode("utf-8")
        assert 'id="__init"' not in home
        home_refs = list(dict.fromkeys(re.findall(r'(?:href|src)="(/static/[^"]+)"', home)))
        assert any(re.match(r"/static/landing\.[0-9a-f]+\.css$", u) for u in home_refs), home_refs
        assert any(re.match(r"/static/landing\.[0-9a-f]+\.js$", u) for u in home_refs), home_refs
        assert len(home_refs) == 2, home_refs
        assert not any(any(x in u for x in ("/report.", "/card.", "/chat.", "/scan.")) for u in home_refs), home_refs

        home_raw, home_wire = _inline_jscss_bytes(home)
        for u in home_refs:
            st, h, w, r = _get(base + u, {"Accept-Encoding": "gzip"})
            assert st == 200
            assert "immutable" in (h.get("Cache-Control") or "")
            assert h.get("ETag")
            assert h.get("Content-Encoding") == "gzip"
            assert "accept-encoding" in (h.get("Vary") or "").lower()
            home_raw += len(r)
            home_wire += len(w)
            # 304 on matching ETag
            req304 = urllib.request.Request(base + u, headers={"If-None-Match": h["ETag"], "Accept-Encoding": "gzip"})
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req304, timeout=5)
            assert exc.value.code == 304
        assert home_wire < 10_000, f"landing JS+CSS wire too large: {home_wire} B"
        assert home_raw < 25_000, f"landing JS+CSS raw too large: {home_raw} B"

        # 2. Finished /s/<slug> inlines pre-minified report CSS+JS (0 extra RTT, 0 FOUC, instant paint) + lazy /static map
        _, hdr_rep, _, raw_rep = _get(base + "/s/demoReport01", {"Accept-Encoding": "gzip"})
        assert hdr_rep.get("Content-Encoding") == "gzip"
        rep_html = raw_rep.decode("utf-8")
        assert "<html lang=en class=is-report>" in rep_html
        rep_refs = list(dict.fromkeys(re.findall(r'(?:href|src)="(/static/[^"]+)"', rep_html)))
        assert rep_refs == [], f"finished /s/<slug> should not block first paint on external /static refs: {rep_refs}"
        assert "<style>" in rep_html and "window.__bootAssets=" in rep_html

        m_u = re.search(r"window\.__U=(\{[^;]+\})", rep_html)
        assert m_u, "lazy URL map window.__U missing"
        umap = json.loads(m_u.group(1))
        for k in ("sessions", "scan", "actions", "chat"):
            assert k in umap, umap
            st, h_l, _, _ = _get(base + "/static/" + umap[k], {"Accept-Encoding": "gzip"})
            assert st == 200 and "immutable" in (h_l.get("Cache-Control") or "")

        rep_raw, rep_wire = _inline_jscss_bytes(rep_html)
        # >50% reduction vs origin/main baseline (135,529 raw / 43,384 wire), 0 extra RTT
        assert rep_wire < 21_692, f"report JS+CSS wire did not beat 50% target: {rep_wire} B (target < 21,692)"
        assert rep_raw < 67_764, f"report JS+CSS raw did not beat 50% target: {rep_raw} B (target < 67,764)"

        # 3. Stale deploy hash gets an explicit non-cached 410 Gone (not 404), while unknown paths get 404
        for stale in ("/static/actions.00000000.js", "/static/landing.deadbeef.css", "/static/report.12345678.js"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(base + stale, timeout=5)
            assert exc.value.code == 410, f"expected 410 Gone for stale hash {stale}, got {exc.value.code}"
            assert exc.value.headers.get("X-Asset-Stale") == "1"
            assert "no-store" in (exc.value.headers.get("Cache-Control") or "")
            assert json.loads(exc.value.read()).get("reload") is True

        for bad in ("/static/live_stream_site.py", "/static/../live_stream_site.py", "/static/nonexistent.js"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(base + bad, timeout=5)
            assert exc.value.code == 404
    finally:
        proc.kill()
        proc.wait()


def test_split_js_bundles_run_cleanly_in_order():
    """Fails on base: split browser bundles must execute cleanly in load order for landing and report."""
    sys.path.insert(0, ULTRA)
    try:
        import live_stream_site as L
    finally:
        sys.path.pop(0)

    assert hasattr(L, "_build_static_bundles")
    bundles = L._build_static_bundles(L.PAGE.encode("utf-8"))
    by_name = {k.split(".", 1)[0]: v["raw"].decode("utf-8") for k, v in bundles["files"].items() if k.endswith(".js")}
    rep_inline = re.search(r"<script>window\.__U=\{[^;]+\};(.*?)</script>", bundles["boot_mid"].decode("utf-8"), re.S)
    run_inline = re.search(r"<script>window\.__U=\{[^;]+\};(.*?)</script>", bundles["running_html"].decode("utf-8"), re.S)
    assert rep_inline and run_inline
    by_name["report"] = rep_inline.group(1)
    by_name["running"] = run_inline.group(1)
    node = shutil.which("node")
    assert node, "node required"

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
function makeEl(tag) {
  const cls = new Set();
  return {
    tagName: (tag || 'div').toUpperCase(),
    dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], open: false, hidden: false,
    _html: '', _text: '',
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return this.attrs[k]; },
    appendChild(c) { this.children.push(c); this.childNodes.push(c); return c; },
    insertBefore(c) { this.children.unshift(c); this.childNodes.unshift(c); return c; },
    replaceChild(n, o) { const i = this.children.indexOf(o); if (i >= 0) this.children[i] = n; return o; },
    insertAdjacentHTML() {}, removeChild(c) { this.children = this.children.filter(x => x !== c); },
    remove() {}, addEventListener() {}, closest() { return null; }, focus() {}, scrollIntoView() {},
    classList: {
      add(...a) { a.forEach(x => cls.add(x)); },
      remove(...a) { a.forEach(x => cls.delete(x)); },
      toggle(x, f) { if (f === undefined) { if (cls.has(x)) cls.delete(x); else cls.add(x); } else if (f) cls.add(x); else cls.delete(x); },
      contains(x) { return cls.has(x); },
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    get innerHTML() { return this._html; }, set innerHTML(v) { this._html = String(v); },
    get textContent() { return this._text; }, set textContent(v) { this._text = String(v); },
    get childElementCount() { return this.children.length; },
  };
}
function runSet(pathname, names, initSnap, uMap) {
  const byId = {};
  if (initSnap) {
    const el = makeEl('script');
    el.textContent = JSON.stringify(initSnap);
    byId.__init = el;
  }
  const ctx = {
    URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
    encodeURIComponent, decodeURIComponent, CSS: { escape: s => s },
    performance: { now: () => 0 }, requestAnimationFrame: () => 0,
    setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
    addEventListener: () => {},
    fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve([]), text: () => Promise.resolve('') }),
    EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
    location: { pathname, search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090', reload: () => {} },
    history: { pushState: () => {} },
    document: {
      hidden: false, head: makeEl('head'), body: makeEl('body'),
      getElementById: id => byId[id] || (id === '__init' || id === '__assets' ? null : (byId[id] = makeEl('div'))),
      createElement: tag => makeEl(tag),
      createDocumentFragment: () => ({ _isFrag: true, children: [], get childNodes() { return this.children; }, appendChild(c) { this.children.push(c); return c; } }),
      addEventListener: () => {}, querySelectorAll: () => [],
    },
  };
  ctx.window = ctx;
  ctx.__U = uMap || {};
  vm.createContext(ctx);
  for (const n of names) vm.runInContext(payload[n], ctx);
  return { ctx, byId };
}
// 1. Landing entry bundle
runSet('/', ['landing']);
// 2. Finished report entry bundle with inline __init snapshot (also exercises lazy actions chunk)
const rep = runSet('/s/demoReport01', ['report', 'actions'], {
  seq: 1, _ver: 1, total: 42, pages: 10, domain_count: 1, mode: 'report', status: 'done', done: true,
  report: {
    total: 42, likely: 40, possible: 2, pages: 10, direct_media: 32,
    domains: [{ domain: 'site01.example', n: 42 }], aliases: ['democreator'],
    phase: 'done', cse_sites: [], top_leaks: [], google_total: 0, handle: 'democreator', quote: 250,
  },
  by_domain: { 'site01.example': [{ url: 'https://site01.example/a.jpg', kind: 'image', bucket: 'LIKELY' }] },
  recent: [], scan: { running: false, lines: [] }, dm: {},
});
if (rep.byId.h_leaks.textContent !== '42') {
  console.error('report bundle failed to render count:', rep.byId.h_leaks.textContent);
  process.exit(1);
}
// 3. Running live-scan inline JS + lazy card/actions/chat chunks
runSet('/s/demoReport01', ['running', 'card', 'actions', 'chat']);
// 4. Stale deploy hash (410 Gone) triggers clean reload in an old open tab
const oldTab = runSet('/s/demoReport01', ['report'], null, { actions: 'actions.00000000.js' });
let reloaded = 0;
oldTab.ctx.location.reload = () => { reloaded++; };
oldTab.ctx.setTimeout = fn => { fn(); return 1; };
oldTab.ctx.fetch = () => Promise.resolve({ ok: false, status: 410 });
oldTab.ctx.document.head.appendChild = el => { if (el.onerror) el.onerror(new Error('410')); };
oldTab.ctx.document.getElementById('exportload').onclick();
Promise.resolve().then(() => Promise.resolve()).then(() => {
  if (reloaded !== 1) { console.error('stale 410 did not reload old tab:', reloaded); process.exit(1); }
});
"""
    r = subprocess.run([node, "-e", harness], input=json.dumps(by_name), capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"split JS execution failed:\n{r.stderr or r.stdout}"


def test_prefix_mode_root_shows_sessions_without_is_report(tmp_path):
    """In --prefix mode, / drops class=is-report and loads the sessions bundle so #sessionssec renders."""
    root = _setup_demo_root(tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "SCAN_ENABLED": "0",
    }
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open", "--prefix", "webscans/webscan_demo"],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("ultra --prefix did not start")

        _, _, _, raw_home = _get(base + "/", {"Accept-Encoding": "gzip"})
        home = raw_home.decode("utf-8")
        assert "class=is-report" not in home
        refs = list(dict.fromkeys(re.findall(r'(?:href|src)="(/static/[^"]+)"', home)))
        sess_url = next((u for u in refs if re.match(r"/static/sessions\.[0-9a-f]+\.js$", u)), None)
        css_url = next((u for u in refs if re.match(r"/static/landing_ext\.[0-9a-f]+\.css$", u)), None)
        assert sess_url, f"missing sessions bundle on --prefix /: {refs}"
        assert css_url, f"missing landing_ext CSS on --prefix /: {refs}"
        st_c, _, _, _ = _get(base + css_url, {"Accept-Encoding": "gzip"})
        st_s, _, _, sess_raw = _get(base + sess_url, {"Accept-Encoding": "gzip"})
        assert st_c == 200 and st_s == 200

        # Execute the exact script sequence served on --prefix / in Node VM and verify #sessionssec renders
        scripts = []
        for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", home, re.S):
            attrs, body = m.group(1), m.group(2)
            sm = re.search(r'src="(/static/[^"]+)"', attrs)
            if sm:
                assert sm.group(1) == sess_url
                scripts.append(sess_raw.decode("utf-8"))
            elif "application/json" not in attrs:
                scripts.append(body)

        node = shutil.which("node")
        assert node, "node required"
        vm_check = r"""
const fs = require('fs'), vm = require('vm');
const scripts = JSON.parse(fs.readFileSync(0, 'utf8'));
const byId = {};
const mk = () => ({ dataset: {}, attrs: {}, style: {}, children: [], childNodes: [], hidden: false, innerHTML: '', textContent: '',
  classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
  setAttribute(k, v){ this.attrs[k] = String(v); }, getAttribute(k){ return this.attrs[k] || null; },
  addEventListener(){}, querySelector(){ return null; }, querySelectorAll(){ return []; }, appendChild(c){ this.children.push(c); return c; } });
let fetchedSessions = 0;
const fakeList = JSON.stringify([{ slug: 'demoReport01', handle: 'democreator', state: 'done', total: 65, sites: 4 }]);
const ctx = {
  URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
  encodeURIComponent, decodeURIComponent, CSS: { escape: s => s }, performance: { now: () => 0 },
  requestAnimationFrame: () => 0, setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  addEventListener: () => {}, sessionStorage: {},
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; this.readyState = 1; },
  fetch: (u) => { if (String(u).startsWith('/api/sessions')) fetchedSessions++; return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(fakeList), json: () => Promise.resolve(JSON.parse(fakeList)) }); },
  location: { pathname: '/', search: '', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090', reload: () => {} },
  history: { pushState: () => {} },
  document: { hidden: false, head: mk(), body: mk(), getElementById: id => byId[id] || (id.startsWith('__') ? null : (byId[id] = mk())),
    createElement: mk, createDocumentFragment: mk, addEventListener: () => {}, querySelectorAll: () => [] },
};
ctx.window = ctx;
vm.createContext(ctx);
for (const code of scripts) vm.runInContext(code, ctx);
Promise.resolve().then(() => Promise.resolve()).then(() => {
  if (!fetchedSessions) { console.error('--prefix / did not fetch /api/sessions'); process.exit(1); }
  if (byId.sessionssec.hidden) { console.error('#sessionssec hidden on --prefix /'); process.exit(1); }
  if (!byId.sesslist.innerHTML.includes('democreator')) { console.error('#sesslist missing row:', byId.sesslist.innerHTML); process.exit(1); }
});
"""
        r = subprocess.run([node, "-e", vm_check], input=json.dumps(scripts), capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, f"--prefix / VM check failed:\n{r.stderr or r.stdout}"
    finally:
        proc.kill()
        proc.wait()
