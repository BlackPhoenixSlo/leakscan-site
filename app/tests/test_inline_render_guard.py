"""Guards (NFO): inline scan render defers off-screen work and avoids forced reflows."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def test_inline_scan_defers_offscreen_and_avoids_grid_reflow():
    src = (ROOT / "site" / "js" / "inline-scan.js").read_text(encoding="utf-8")
    assert "getPropertyValue('--live-grid-cols')" not in src, "avoid getComputedStyle for --live-grid-cols"
    m_fit = re.search(r"function fitSites\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert m_fit and "\n    fit();\n" not in m_fit.group(1), "fitSites must not force synchronous layout on hidden tab"
    assert "fillGrid" in src and "fillSites" in src, "hidden Images/Sites panels must defer population"


def test_scan_engine_reuses_photo_canvas_and_defers_result_event():
    src = (ROOT / "site" / "js" / "scan-engine.js").read_text(encoding="utf-8")
    m_ps = re.search(r"function photoStats\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert m_ps and "if (!_pc)" in m_ps.group(1), "photoStats must reuse a single canvas"
    m_rs = re.search(r"function runScan\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert m_rs and "requestAnimationFrame" in m_rs.group(1), "runScan must defer leakscan:result past hero paint"
