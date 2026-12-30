"""Guards (NFO): /scan/?r= early fetch, single-pass fitPhone, no forced reflows."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def test_scan_page_has_early_fetch_and_engine_consumes_it():
    html = (ROOT / "site" / "scan" / "index.html").read_text(encoding="utf-8")
    eng = (ROOT / "site" / "js" / "scan-engine.js").read_text(encoding="utf-8")
    assert "window.__scanPre=" in html, "scan/index.html must start /api/scan-result/ fetch early"
    assert "window.__scanPre" in eng, "scan-engine.js fetchResult must consume window.__scanPre"


def test_scan_js_avoids_double_render_and_reflows():
    src = (ROOT / "site" / "js" / "scan.js").read_text(encoding="utf-8")
    m_fit = re.search(r"function fitPhone\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert m_fit and "renderGoogle(" not in m_fit.group(1), "fitPhone must trim in place, not re-call renderGoogle()"
    assert "toLocaleString('en-US')" not in src, "num() must avoid Intl.NumberFormat / toLocaleString overhead"
    assert "void b.offsetWidth" not in src, "riseMore must not force synchronous layout"
