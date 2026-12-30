"""Guard (NFO): inline scan must fire POST /api/public-scan before hero skeleton / layout reads."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def test_run_scan_fires_before_hero_layout():
    src = (ROOT / "site" / "js" / "inline-scan.js").read_text(encoding="utf-8")
    m = re.search(r"function scan\([^)]*\)\s*\{(.*?)\n  \}", src, re.S)
    assert m, "scan() not found in site/js/inline-scan.js"
    body = m.group(1)
    i_run = body.find("E.runScan(")
    i_open = body.find("heroOpen(")
    i_layout = body.find("offsetHeight")
    assert i_run >= 0 and i_open >= 0 and i_layout >= 0
    assert i_run < i_open, "E.runScan must fire before heroOpen()"
    assert i_run < i_layout, "E.runScan must fire before reading offsetHeight"
