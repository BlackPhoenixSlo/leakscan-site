"""Guards (NFO): inline scan render defers off-screen work, avoids forced reflows, and fires leakscan:result even with rAF held."""
import pathlib
import re
import shutil
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def test_inline_scan_defers_offscreen_and_avoids_grid_reflow():
    src = (ROOT / "site" / "js" / "inline-scan.js").read_text(encoding="utf-8")
    assert "getPropertyValue('--live-grid-cols')" not in src, "avoid getComputedStyle for --live-grid-cols"
    m_fit = re.search(r"function fitSites\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert m_fit and "\n    fit();\n" not in m_fit.group(1), "fitSites must not force synchronous layout on hidden tab"
    assert "fillSites" in src, "hidden Sites panel must defer population"


def test_scan_engine_reuses_photo_canvas_and_defers_in_listeners():
    eng = (ROOT / "site" / "js" / "scan-engine.js").read_text(encoding="utf-8")
    m_ps = re.search(r"function photoStats\([^)]*\)\s*\{(.*?)\n  \}", eng, re.S)
    assert m_ps and "if (!_pc)" in m_ps.group(1), "photoStats must reuse a single canvas"
    m_rs = re.search(r"function runScan\([^)]*\)\s*\{(.*?)\n  \}", eng, re.S)
    assert m_rs and "requestAnimationFrame" not in m_rs.group(1), "runScan must dispatch leakscan:result synchronously (background-tab Ads conversion)"
    for rel in ("site/js/personalize.js", "site/js/removals.js"):
        s = (ROOT / rel).read_text(encoding="utf-8")
        assert "addEventListener('leakscan:result'" in s and "requestAnimationFrame" in s.split("addEventListener('leakscan:result'")[1][:250], (
            f"{rel} must defer its leakscan:result handler past hero paint"
        )


def test_leakscan_result_fires_with_held_raf():
    """Fails on 65be7b5 (where runScan gated leakscan:result on requestAnimationFrame): background tabs hold rAF."""
    node = shutil.which("node")
    assert node, "node required to run held-rAF guard"
    eng_path = str(ROOT / "site" / "js" / "scan-engine.js")
    script = r"""
const fs = require('fs');
const vm = require('vm');
let fired = 0;
const listeners = {};
const body = 'event: result\ndata: {"slug":"abc12345","handle":"mira","platform":"onlyfans.com","hits":[],"results":[]}\n\nevent: done\ndata: end\n\n';
const ctx = {
  URL, TextDecoder, Uint8Array, Blob, Map, Set, Promise, Math, Date, JSON, Error, Object, Array, String, Number, RegExp, setTimeout, clearTimeout,
  encodeURIComponent, decodeURIComponent,
  CustomEvent: function(type, init) { this.type = type; this.detail = init && init.detail; },
  AbortController: function() { this.signal = {}; this.abort = () => {}; },
  location: { hostname: '127.0.0.1', origin: 'http://127.0.0.1:8000', href: 'http://127.0.0.1:8000/', search: '' },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  performance: { mark: () => {} },
  requestAnimationFrame: () => 0, // held rAF (background tab): callback never runs
  fetch: () => Promise.resolve({ ok: true, text: () => Promise.resolve(body) }),
  document: {
    body: { dataset: {} },
    currentScript: { src: 'http://127.0.0.1:8000/js/scan-engine.js' },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent: (ev) => { (listeners[ev.type] || []).forEach(fn => fn(ev)); },
  },
};
ctx.window = ctx;
ctx.parent = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
ctx.document.addEventListener('leakscan:result', () => { fired++; });
ctx.LeakScanEngine.runScan({
  platform: 'onlyfans.com', handle: 'mira',
  onResult: () => {},
  onError: (e) => { console.error(e); process.exit(2); },
}).then(() => {
  if (fired !== 1) { console.error('expected fired=1 with held rAF, got', fired); process.exit(1); }
});
"""
    r = subprocess.run([node, "-e", script, eng_path], capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, f"held-rAF guard failed: {r.stderr or r.stdout}"
