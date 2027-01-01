"""Regression tests (NJC BUG B09): escape external domains/URLs in HTML sinks and refuse non-http(s) hrefs."""
import gzip
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"
HOSTILE_DOM = '<img src=x onerror="window.__xss=(window.__xss||0)+1">.example'
HOSTILE_ATTR_URL = 'https://evil.example/" onmouseover="window.__xss=(window.__xss||0)+1'
JS_URL = "javascript:window.__xss=(window.__xss||0)+1"
JS_UPPER_URL = "  JaVaScRiPt:alert(1)"
DATA_URL = "data:text/html,<script>window.__xss=99</script>"
SAFE_URL = "https://site01.example/janedoee/photo1.jpg"


def _inline_jscss_bytes(html_text: str):
    css_parts = re.findall(r"<style\b[^>]*>(.*?)</style>", html_text, re.S | re.I)
    js_parts = []
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", html_text, re.S | re.I):
        attrs, body = m.group(1), m.group(2)
        if 'id="__init"' in attrs or 'id="__assets"' in attrs or "src=" in attrs.lower():
            continue
        js_parts.append(body)
    raw = sum(len(s.encode("utf-8")) for s in css_parts + js_parts)
    gz = len(gzip.compress(("\n".join(css_parts + js_parts)).encode("utf-8"), 6))
    return raw, gz


def _extract_js(src: str) -> str:
    m = re.search(r"<script>\n(.*?)\n</script>", src, re.S)
    assert m, "inline <script> block not found in live_stream_site.py"
    return m.group(1)


def test_b09_js_sinks_escape_html_and_refuse_non_http_schemes():
    """Fails on main: hostLink, renderGroups, renderTop, gMasonryPanel, gWebPanel, buildWallTile,
    renderMega, renderGoogleAlso, renderDM and _makeLinkLi allow raw HTML or javascript:/data: hrefs."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    js = _extract_js((ULTRA / "live_stream_site.py").read_text(encoding="utf-8"))
    harness = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) throw new Error('script not found');

function makeEl(tag) {
  const el = {
    tagName: (tag || 'DIV').toUpperCase(),
    attrs: {}, dataset: {}, style: {}, children: [], childNodes: [],
    textContent: '', _html: '', hidden: false,
    classList: { _s: new Set(), add(...a){a.forEach(x=>this._s.add(x))}, remove(...a){a.forEach(x=>this._s.delete(x))}, contains(x){return this._s.has(x)}, toggle(x,v){v===undefined?(this._s.has(x)?this._s.delete(x):this._s.add(x)):(v?this._s.add(x):this._s.delete(x));return this._s.has(x);} },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'href') this.href = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : (k === 'href' ? (this.href || null) : null); },
    removeAttribute(k) { delete this.attrs[k]; if (k === 'href') delete this.href; },
    addEventListener() {},
    appendChild(c) { this.children.push(c); this.childNodes.push(c); return c; },
    insertBefore(c) { this.children.push(c); this.childNodes.push(c); return c; },
    remove() {},
    insertAdjacentHTML(pos, h) { this._html += String(h); },
    querySelector(sel) {
      if (sel === 'a.tu') return this._a || (this._a = makeEl('a'));
      return makeEl('span');
    },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return this._html; },
    set(v) { this._html = String(v); },
  });
  return el;
}

const byId = {};
const doc = {
  body: makeEl('body'), head: makeEl('head'), hidden: false,
  getElementById(id) { return byId[id] || (byId[id] = makeEl('div')); },
  createElement(t) { return makeEl(t); },
  createDocumentFragment() { return makeEl('frag'); },
  createTextNode(t) { return { textContent: String(t) }; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
global.document = doc;
global.window = global;
global.location = { pathname: '/s/testslug01', origin: 'http://127.0.0.1:8090', host: '127.0.0.1:8090', search: '' };
global.history = { pushState() {} };
global.addEventListener = () => {};
global.requestAnimationFrame = () => 0;
global.cancelAnimationFrame = () => {};
global.performance = { now: () => 0 };
global.URL = URL;
global.URLSearchParams = URLSearchParams;
global.AbortController = AbortController;
global.EventSource = function(){ this.addEventListener=()=>{}; this.close=()=>{}; };
global.fetch = () => Promise.resolve({ ok: false, json: () => Promise.resolve({}) });

// Strip boot call at end if any
const code = m[1].replace(/\nboot\(\);?\s*$/, '\n');
const fn = new Function(code + `
return {
  hostLink, gMasonryPanel, gWebPanel, renderGroups, renderTop, buildWallTile,
  renderDM, renderMega, renderGoogleAlso, _makeLinkLi, renderSessions, byId, makeEl: ce
};
`);
const api = fn();

const H_DOM = '<img src=x onerror="window.__xss=1">.example';
const H_ATTR = 'https://evil.example/" onmouseover="window.__xss=1';
const JS_U = 'javascript:alert(1)';
const JS_UP = '  JaVaScRiPt:alert(1)';
const DATA_U = 'data:text/html,<script>alert(1)</script>';
const OK_U = 'https://site01.example/janedoee/1.jpg';

function assertSafeHtml(label, html) {
  if (/<img\s+src=x/i.test(html)) throw new Error(label + ' unescaped <img>: ' + html);
  if (/"\s+onmouseover=/i.test(html)) throw new Error(label + ' attribute breakout: ' + html);
  if (/href\s*=\s*["']?\s*(?:javascript|data|vbscript):/i.test(html)) {
    throw new Error(label + ' unsafe href scheme: ' + html);
  }
}

// 1. hostLink
assertSafeHtml('hostLink(dom)', api.hostLink(H_DOM, ''));
assertSafeHtml('hostLink(attr)', api.hostLink('evil.example', H_ATTR));
if (api.hostLink('evil.example', JS_U) !== '') throw new Error('hostLink accepted javascript:');
if (api.hostLink('evil.example', DATA_U) !== '') throw new Error('hostLink accepted data:');
if (!api.hostLink('site01.example', OK_U).includes('href="https://site01.example/janedoee/1.jpg"')) {
  throw new Error('hostLink broke valid https URL');
}

// 2. gMasonryPanel
const mp = api.gMasonryPanel('janedoee', [
  { host: H_DOM, page: JS_U, src: 'https://cdn.example/" onerror="alert(1)' },
  { host: 'site01.example', page: DATA_U, src: '/asset?p=a.jpg' },
  { host: 'site01.example', page: OK_U, src: '/asset?p=b.jpg' },
], 'janedoee');
assertSafeHtml('gMasonryPanel', mp);
if (!mp.includes('href="https://site01.example/janedoee/1.jpg"')) throw new Error('gMasonryPanel broke valid https');
const own = api.gMasonryPanel('janedoee', [{ host: 'site01.example', page: '', src: '/asset?p=c.jpg' }], 'janedoee');
if (!own.includes('href="/asset?p=c.jpg"')) throw new Error('gMasonryPanel lost the link to our own image');

// 3. gWebPanel (including favFor initial char '<')
const wp = api.gWebPanel('janedoee', [
  { url: JS_U, dom: H_DOM, title: '<b>t</b>', snip: 's' },
  { url: DATA_U, dom: 'evil.example', title: 't', snip: 's' },
  { url: OK_U, dom: 'site01.example', title: 'ok', snip: 's' },
]);
assertSafeHtml('gWebPanel', wp);
if (wp.includes('><</span>')) throw new Error('gWebPanel unescaped favFor initial <');
if (!wp.includes('href="https://site01.example/janedoee/1.jpg"')) throw new Error('gWebPanel broke valid https');

// 4. renderGroups
api.renderGroups([{ domain: H_DOM, n: 5 }]);
const grpHtml = byId.groups.children.map(c => c._html).join('');
assertSafeHtml('renderGroups', grpHtml);

// 5. renderTop (create + update)
api.renderTop({ [H_DOM]: [{ url: JS_U, kind: 'image' }], 'site01.example': [{ url: H_ATTR, kind: 'image' }] }, [
  { domain: H_DOM, n: 3 }, { domain: 'site01.example', n: 2 },
]);
const topHtml = byId.toplist.children.map(c => c._html).join('');
assertSafeHtml('renderTop', topHtml);
api.renderTop({ [H_DOM]: [{ url: DATA_U, kind: 'image' }] }, [{ domain: H_DOM, n: 4 }]);
for (const li of byId.toplist.children) {
  const h = li._a && li._a.getAttribute('href');
  if (h && /^(?:javascript|data):/i.test(h)) throw new Error('renderTop update set unsafe href: ' + h);
}

// 6. buildWallTile
const wt1 = api.buildWallTile({ domain: H_DOM, url: JS_U }, api.makeEl('img'));
assertSafeHtml('buildWallTile(js)', wt1._html);
if (wt1.children.some(c => c.tagName === 'A' && c.href)) throw new Error('buildWallTile created wlink for javascript:');
const wt2 = api.buildWallTile({ domain: H_DOM, url: DATA_U }, api.makeEl('img'));
assertSafeHtml('buildWallTile(data)', wt2._html);
if (wt2.children.some(c => c.tagName === 'A' && c.href)) throw new Error('buildWallTile created wlink for data:');
const wt3 = api.buildWallTile({ domain: 'site01.example', url: OK_U }, api.makeEl('img'));
if (!wt3.children.some(c => c.tagName === 'A' && c.href === OK_U)) throw new Error('buildWallTile broke valid https');

// 7. renderDM, renderMega, renderGoogleAlso, _makeLinkLi
api.renderDM({ instagram: JS_U, telegram: OK_U, whatsapp: DATA_U });
if (byId.dmrow.children.length !== 1 || byId.dmrow.children[0].href !== OK_U) {
  throw new Error('renderDM did not refuse non-http(s) hrefs');
}
api.renderMega([{ url: JS_UP, title: '<b>pack</b>', site: 's' }, { url: OK_U, title: 'ok', site: 's' }]);
assertSafeHtml('renderMega', byId.megalist._html);
api.renderGoogleAlso({ google_total: 10, cse_sites: [{ domain: H_DOM, url: JS_U, occ: 2 }], top_leaks: [DATA_U, OK_U] });
assertSafeHtml('renderGoogleAlso(gsites)', byId.gsites._html);
assertSafeHtml('renderGoogleAlso(gtop)', byId.gtop._html);
const liBad = api._makeLinkLi({ url: JS_U });
if (liBad.children[0].href) throw new Error('_makeLinkLi allowed javascript: href');
const liBad2 = api._makeLinkLi({ url: DATA_U });
if (liBad2.children[0].href) throw new Error('_makeLinkLi allowed data: href');
const liOk = api._makeLinkLi({ url: OK_U });
if (liOk.children[0].href !== OK_U) throw new Error('_makeLinkLi broke valid https');

console.log('ALL_SINKS_SAFE');
process.exit(0);
"""
    r = subprocess.run([node, "-e", harness, str(ULTRA / "live_stream_site.py")],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"B09 JS harness failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert "ALL_SINKS_SAFE" in r.stdout


def test_b09_stays_under_report_size_guard():
    saved = list(sys.path)
    sys.path.insert(0, str(ULTRA))
    try:
        import live_stream_site as L
    finally:
        sys.path[:] = saved
    b = L._build_static_bundles(L.PAGE.encode("utf-8"))
    rep_html = (b["boot_pre"] + b"{}" + b["boot_mid"] + b["boot_tail_plain"]).decode("utf-8")
    raw, gz = _inline_jscss_bytes(rep_html)
    assert gz < 21_692, f"B09 exceeded report JS+CSS wire limit: {gz} B (limit < 21,692)"
    assert raw < 67_764, f"B09 exceeded report JS+CSS raw limit: {raw} B"


def test_b09_hostile_domain_and_url_in_real_browser(tmp_path):
    """Real Chromium test: loads live_stream_site.py with hostile domain + javascript:/data: URLs."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        pytest.skip("playwright not installed")

    root = tmp_path / "ultra"
    shutil.copytree(
        ULTRA, root,
        ignore=shutil.ignore_patterns("webscans", ".live_sessions", "exports", "campaigns", ".env*", "__pycache__"),
    )
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    exdir = root / "exports" / "webscans" / "webscan_xss_latest"
    exdir.mkdir(parents=True, exist_ok=True)
    rows = [
        {"domain": HOSTILE_DOM, "url": JS_URL, "bucket": "LIKELY"},
        {"domain": HOSTILE_DOM, "url": DATA_URL, "bucket": "LIKELY"},
        {"domain": "evil.example", "url": HOSTILE_ATTR_URL, "bucket": "LIKELY"},
        {"domain": "site01.example", "url": SAFE_URL, "bucket": "LIKELY"},
    ]
    (exdir / "metadata.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    (root / "webscans" / "webscan_xss.cse.json").write_text(
        json.dumps({
            "google_total": 4,
            "sites": [{"domain": HOSTILE_DOM, "url": JS_URL, "occ": 2}],
            "top_leaks": [JS_URL, DATA_URL, SAFE_URL],
        }),
        encoding="utf-8",
    )
    (root / "webscans" / "webscan_xss.mega.json").write_text(
        json.dumps([{"url": JS_UPPER_URL, "title": '<img src=x onerror="window.__xss=77">', "site": "mega"}]),
        encoding="utf-8",
    )
    (root / ".live_sessions" / "xssTest001.json").write_text(
        json.dumps({"slug": "xssTest001", "handle": "janedoee", "prefix": "webscans/webscan_xss", "created": 1700000000}),
        encoding="utf-8",
    )

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=str(root), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        with sync_playwright() as pw:
            try:
                br = pw.chromium.launch(
                    headless=True,
                    args=["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"],
                )
            except Exception as exc:
                pytest.skip(f"chromium binary unavailable: {exc}")
            try:
                page = br.new_page(viewport={"width": 1280, "height": 900})
                page.goto(f"{base}/s/xssTest001", wait_until="domcontentloaded", timeout=15000)
                page.wait_for_function(
                    "() => document.querySelectorAll('#groups details').length >= 2",
                    timeout=10000,
                )
                # Expand the first group to exercise lazy _makeLinkLi as well
                page.locator("#groups details summary").first.click()
                page.wait_for_timeout(800)
                res = page.evaluate("""() => {
                    const badImgs = document.querySelectorAll('img[src="x"]').length;
                    const badHrefs = [...document.querySelectorAll('a[href]')]
                        .map(a => a.getAttribute('href') || '')
                        .filter(h => /^(?:javascript|data|vbscript):/i.test(h.trim()));
                    const hasSafe = [...document.querySelectorAll('a[href]')]
                        .some(a => (a.getAttribute('href') || '').startsWith('https://site01.example/'));
                    return { xss: window.__xss || 0, badImgs, badHrefs, hasSafe };
                }""")
                assert res["xss"] == 0, f"XSS executed in browser: {res}"
                assert res["badImgs"] == 0, f"Injected <img src=x> found in DOM: {res}"
                assert res["badHrefs"] == [], f"Unsafe non-http(s) hrefs rendered: {res['badHrefs']}"
                assert res["hasSafe"], "Legitimate https:// link was dropped"
            finally:
                br.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
            proc.wait()


def _render_report(extra):
    sys.path.insert(0, str(ULTRA))
    try:
        import make_report as R
    finally:
        sys.path.remove(str(ULTRA))
    dom = {HOSTILE_DOM: [HOSTILE_ATTR_URL], "js.example": [JS_URL], "up.example": [JS_UPPER_URL],
           "data.example": [DATA_URL], "site01.example": [SAFE_URL, *extra]}
    k = dict(brand="b", name="</script><script>window.__xss=1</script>", aliases=[], shots=[], likely_dom=dom,
             top=[(d, u) for d, u in dom.items()], top_max=1, quote=250, monthly=200, n_likely=6,
             n_domains=5, n_media=1, contacts={}, stamp="", n_scanned=1, ig="", tg="",
             gallery=[{"img": "data:image/png;base64,AA==", "domain": "site01.example", "link": SAFE_URL, "data": True}],
             cse={"images": ['x" onerror="window.__xss=1'], "sites": [{"domain": HOSTILE_DOM, "url": JS_URL}],
                  "top_leaks": [DATA_URL, SAFE_URL], "total": 1})
    return R.render(**k)


def test_b09_report_html_refuses_hostile_urls_and_keeps_good_ones():
    """Fails without the make_report.py half: '</script>' in a URL ended the inline script, javascript:/data: links were clickable."""
    good = "https://site01.example/a(b)?x=1&y=%20z&copy=2#f"
    hostile = "https://site01.example/</script><script>window.__xss=1</script>"
    page = _render_report([good, hostile])
    assert page.count("</script>") == 1
    assert not re.search(r'href="\s*(?:javascript|data|vbscript):', page, re.I)
    assert "<img src=x" not in page and '" onerror="window' not in page and '" onmouseover="' not in page
    assert 'href="https://site01.example/a(b)?x=1&amp;y=%20z&amp;copy=2#f"' in page
    links = json.loads(re.search(r"const LINKS=(\[.*?\]), F=", page).group(1))
    assert good in links and hostile in links


def test_b09_pdf_step_does_not_rebuild_domains_as_html():
    src = (ULTRA / "report_to_pdf.py").read_text(encoding="utf-8")
    assert "r.dom +" not in src and ".textContent = rows[i].dom" in src
