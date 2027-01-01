"""Guard tests (NJC PR B): dead inline CSS/JS/HTML stays removed and report bundle shrinks."""
import gzip
import pathlib
import re
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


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


def test_pr_b_dead_css_js_absent():
    src = (ULTRA / "live_stream_site.py").read_text(encoding="utf-8")
    for dead in (".wtile .cap .c{", "_ssChunkTimer", "_gdeepGen", "gsmob", "im.className='wimg'",
                 "CSE_DRIP", "id=asksend", "streamScan._es=se;const log=$('scanlog');"):
        assert dead not in src, f"dead CSS/JS/HTML token still present: {dead}"
    assert 'class="gspanel"' in src, "gspanel double quotes must be preserved for fake-DOM guard tests"

    # Not dead: the only retry of renderDM when actions.js failed on the landing page (featInit is already true there).
    assert "if(featInit&&Object.values(DM).some(Boolean))_need('actions',()=>renderDM(DM),1);" in src

    mr = (ULTRA / "make_report.py").read_text(encoding="utf-8")
    assert "@keyframes marq" not in mr and ".strip .track" not in mr

    pdf = (ULTRA / "report_to_pdf.py").read_text(encoding="utf-8")
    assert ".gt,.mt,.stat,.bar{break-inside:avoid}" not in pdf
    assert ".stat,.bar,.gt,.mt,.grow{break-inside:avoid}" in pdf


def test_pr_b_report_inline_jscss_shrunk_under_cap():
    saved = list(sys.path)
    sys.path.insert(0, str(ULTRA))
    try:
        import live_stream_site as L
    finally:
        sys.path[:] = saved
    b = L._build_static_bundles(L.PAGE.encode("utf-8"))
    rep_html = (b["boot_pre"] + b"{}" + b["boot_mid"] + b["boot_tail_plain"]).decode("utf-8")
    raw, gz = _inline_jscss_bytes(rep_html)
    assert gz < 21_692, f"report inline JS+CSS wire exceeded cap: {gz}"
    assert gz <= 21_630, f"expected PR B shrinkage vs 21,684 B baseline, got {gz}"
    assert raw <= 61_950, f"expected PR B raw shrinkage vs 62,136 B baseline, got {raw}"
