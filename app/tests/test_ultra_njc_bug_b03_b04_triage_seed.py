"""Regression tests (NJC BUG B03+B04): webscans/ prefix resolution for seed/triage/seedurl + stdlib html.parser without bs4/lxml/curl_cffi."""
import importlib
import importlib.abc
import json
import os
import pathlib
import subprocess
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


class _BlockImports(importlib.abc.MetaPathFinder):
    def __init__(self, blocked):
        self.blocked = set(blocked)

    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".", 1)[0]
        if top in self.blocked:
            raise ModuleNotFoundError(f"blocked in test: {fullname}", name=fullname)
        return None


def _run_py_blocked(code: str, cwd: pathlib.Path, blocked=("bs4", "lxml", "curl_cffi")):
    blocker = (
        "import importlib.abc, sys\n"
        f"_BLK = {set(blocked)!r}\n"
        "class _B(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname.split('.', 1)[0] in _BLK:\n"
        "            raise ModuleNotFoundError(f'blocked: {fullname}', name=fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _B())\n"
        "for _k in list(sys.modules):\n"
        "    if _k.split('.', 1)[0] in _BLK: sys.modules.pop(_k, None)\n"
    )
    return subprocess.run(
        [sys.executable, "-c", blocker + code],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_b04_slug_probe_extract_tiles_without_bs4_lxml_curl_cffi():
    """Fails on main: importing slug_probe without bs4/lxml raises ModuleNotFoundError."""
    code = r"""
import fetch_common, slug_probe
assert fetch_common.BACKEND == 'urllib', f'expected urllib fallback, got {fetch_common.BACKEND}'

# A. route tiles (nested span text, HTML entity, img fallback title, nav/offsite filtering)
html_a = '''<html><body>
  <a href="/video/12345/janedoee-leaked-clip"><span>Jane &amp; Doe</span> Clip</a>
  <a href="/gallery/99999/other-model-set"><img alt="Other Model Set" src="/thumbs/1.jpg" /></a>
  <a href="https://ads.other.example/video/111/janedoee-ad">Ad</a>
  <a href="/login">Login</a>
  <a href="/video/12345/janedoee-leaked-clip" title="Longer Title For Jane Doe Clip">x</a>
</body></html>'''
tiles_a = slug_probe.extract_tiles("https://site01.example/search/janedoee", html_a)
assert len(tiles_a) == 2, tiles_a
by_id = {t["id"]: t for t in tiles_a}
assert by_id["12345"]["slug"] == "janedoee-leaked-clip"
assert by_id["12345"]["title"] == "Longer Title For Jane Doe Clip"
assert by_id["99999"]["title"] == "Other Model Set"

# B. thumbnail tiles (model-slug grid with self-closing img + ad filtering)
html_b = '''<html><body>
  <a href="/models/janedoee-official/"><img alt="JaneDoee Official" src="/cdn/m1.jpg"/></a>
  <a href="/models/logo-banner/"><img alt="Site Logo" src="/cdn/logo.png"/></a>
</body></html>'''
tiles_b = slug_probe.extract_tiles("https://site02.example/search/janedoee", html_b)
assert len(tiles_b) == 1 and tiles_b[0]["slug"] == "janedoee-official", tiles_b

# C. sluggy last-segment fallback
html_c = '''<html><body>
  <a href="/creator-jane-doe-leaks">Jane &amp; Co</a>
</body></html>'''
tiles_c = slug_probe.extract_tiles("https://site03.example/search/janedoee", html_c)
assert len(tiles_c) == 1 and tiles_c[0]["slug"] == "creator-jane-doe-leaks", tiles_c
assert tiles_c[0]["title"] == "Jane & Co"
print("STDLIB_PARSE_OK")
"""
    r = _run_py_blocked(code, ULTRA)
    assert r.returncode == 0, f"STDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert "STDLIB_PARSE_OK" in r.stdout


def test_b03_pipeline_steps_passes_webscans_prefix_and_scan_to_seed_triage_seedurl():
    """Fails on main: pipeline_steps strips webscans/ via basename and omits --scan/--prefix/--politeness."""
    code = r"""
import pipeline_steps as ps
ctx = {
    "name": "Jane Doe", "brand": "Jane Doe", "slug": "janedoee",
    "prefix": "webscans/webscan_abc123", "aliases_file": "webscans/webscan_abc123-aliases.txt",
    "alias_csv": "janedoee", "strong": "janedoee", "domains": "", "fast": False,
    "partial_crawl": False, "resume_crawl": False, "only": "seed,crawl,clean,triage,export",
}
seed_step = next(s for s in ps.STEPS if s["id"] == "seed")
seed_argv = seed_step["cmd"](ctx)
assert "--prefix" in seed_argv and seed_argv[seed_argv.index("--prefix") + 1] == "webscans/webscan_abc123", seed_argv
assert seed_argv[seed_argv.index("--out") + 1] == "webscans/webscan_abc123.seed_slugs.json", seed_argv
assert "--no-cache" in seed_argv, "live seeds must not reach the slugs_cache.json every handle shares"

triage_step = next(s for s in ps.STEPS if s["id"] == "triage")
# Force scan file check by checking cmd logic directly with a temp file
import os, tempfile
with tempfile.TemporaryDirectory() as td:
    orig_here = ps.HERE
    ps.HERE = td
    try:
        os.makedirs(os.path.join(td, "webscans"), exist_ok=True)
        for fn in ("slug_triage.py", "seed_url_crawl.py", "recovery_hosts.txt",
                   "webscans/webscan_abc123-scan.json", "webscans/webscan_abc123.crawl.json"):
            open(os.path.join(td, fn), "w").write("[]")
        assert triage_step["cmd"](ctx) is None, "a live scan's export holds crawl URLs only: a DROP could only hide them"
        open(os.path.join(td, "janedoee-scan.json"), "w").write("[]")
        t_argv = triage_step["cmd"](dict(ctx, prefix="janedoee"))
        assert t_argv is not None, "triage step returned None"
        assert "--scan" in t_argv and t_argv[t_argv.index("--scan") + 1] == "janedoee-scan.json", t_argv
        assert "--prefix" in t_argv and t_argv[t_argv.index("--prefix") + 1] == "janedoee", t_argv
        assert "--politeness" in t_argv and float(t_argv[t_argv.index("--politeness") + 1]) >= 0.4, t_argv

        su_step = next(s for s in ps.STEPS if s["id"] == "seedurl")
        su_argv = su_step["cmd"](ctx)
        assert su_argv is not None
        assert "--prefix" in su_argv and su_argv[su_argv.index("--prefix") + 1] == "webscans/webscan_abc123", su_argv
    finally:
        ps.HERE = orig_here
print("PIPELINE_ARGS_OK")
"""
    r = _run_py_blocked(code, ULTRA)
    assert r.returncode == 0, f"STDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert "PIPELINE_ARGS_OK" in r.stdout


def test_b03_b04_seed_and_triage_work_on_webscans_with_private_block_and_pacing(tmp_path):
    """Fails on main: discovery_seed finds 0 slugs and slug_triage crashes/misses crawl_media_hosts on webscans/."""
    work = tmp_path / "ultra"
    import shutil
    shutil.copytree(ULTRA, work, ignore=shutil.ignore_patterns("webscans", ".live_sessions", "exports", "campaigns", ".env*", "__pycache__"))
    (work / "webscans").mkdir(parents=True, exist_ok=True)
    prefix = "webscans/webscan_t1"
    (work / f"{prefix}-aliases.txt").write_text("janedoee\n", encoding="utf-8")
    (work / f"{prefix}-scan.json").write_text(json.dumps([
        {"domain": "site01.example", "method": "profile", "alias": "janedoee",
         "url": "https://site01.example/models/janedoee-58/", "status": 200, "hit": True, "evidence": "profile"},
        {"domain": "echo.example", "method": "search", "alias": "janedoee",
         "url": "https://echo.example/search/janedoee", "status": 200, "hit": True, "evidence": "search-echo"},
        {"domain": "rescued.example", "method": "search", "alias": "janedoee",
         "url": "https://rescued.example/search/janedoee", "status": 200, "hit": True, "evidence": "search-echo"},
        {"domain": "127.0.0.1", "method": "search", "alias": "janedoee",
         "url": "http://127.0.0.1:9999/search/janedoee", "status": 200, "hit": True, "evidence": "search-echo"},
    ]), encoding="utf-8")
    (work / f"{prefix}.crawl.clean.json").write_text(json.dumps([
        {"domain": "rescued.example", "media": ["https://rescued.example/cdn/janedoee-1.jpg"], "pages": []},
    ]), encoding="utf-8")

    code = f"""
import json, os, socket, sys
import leak_crawler, slug_probe, discovery_seed, slug_triage

_orig_gai = socket.getaddrinfo
def _fake_gai(host, port, *a, **kw):
    h = (host or "").strip().lower()
    if h == "rebind.example":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or 80)))]
    if h.endswith(".example"):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 80)))]
    return _orig_gai(host, port, *a, **kw)
socket.getaddrinfo = _fake_gai

# 1. discovery_seed harvests profile slug from webscans/webscan_t1-scan.json
sys.argv = [
    "discovery_seed.py", "--campaign", "webscan_t1", "--prefix", "{prefix}",
    "--name", "Jane Doe", "--tokens", "janedoee",
    "--out", "{prefix}.seed_slugs.json", "--no-cache",
]
discovery_seed.main()
seeded = json.load(open("{prefix}.seed_slugs.json"))
assert seeded.get("site01.example") == ["janedoee-58"], seeded

# 2. Private-host block refuses loopback/private IPs without calling fetch()
fetched = []
def fake_fetch(url, timeout=15, retries=2, hdrs=None):
    fetched.append((url, leak_crawler.MIN_INTERVAL))
    if "echo.example" in url or "rescued.example" in url:
        return 200, url, '<html><a href="/video/101/other-person-clip">Other Person</a></html>'
    if "site01.example" in url:
        return 200, url, '<html><a href="/video/202/janedoee-clip">janedoee</a></html>'
    return 404, url, ""

slug_probe.fetch = fake_fetch
leak_crawler.fetch = fake_fetch

# Verify private URLs blocked directly
for bad_u in ("http://127.0.0.1:8080/a", "http://localhost/a", "http://169.254.169.254/latest/meta-data", "http://10.0.0.5/x", "http://rebind.example/x"):
    r_bad = slug_probe.probe(bad_u, {{"janedoee"}}, set(), timeout=5)
    assert r_bad["status"] == 0 and "blocked" in r_bad["verdict"].lower(), r_bad
assert fetched == [], f"private URL triggered fetch: {{fetched}}"

# 3. slug_triage reads webscans/ scan + crawl_media_hosts, sets MIN_INTERVAL >= 0.4, rescues rescued.example
sys.argv = [
    "slug_triage.py", "--campaign", "webscan_t1", "--prefix", "{prefix}",
    "--scan", "{prefix}-scan.json", "--name", "Jane Doe", "--render", "off",
    "--politeness", "0.4", "--workers", "4",
]
slug_triage.main()
assert leak_crawler.MIN_INTERVAL >= 0.4
assert all("127.0.0.1" not in u for u, _ in fetched), fetched
assert all(iv >= 0.4 for _, iv in fetched), fetched

tj = json.load(open("campaigns/webscan_t1/triage/webscan_t1.triage.json"))
by_host = {{r["host"]: r for r in tj["records"]}}
assert by_host["site01.example"]["triage"] == "KEEP", by_host["site01.example"]
assert by_host["echo.example"]["triage"] == "DROP", by_host["echo.example"]
assert by_host["rescued.example"]["triage"] == "REVIEW" and by_host["rescued.example"]["crawl_media"] == 1, by_host["rescued.example"]
assert by_host["127.0.0.1:9999"]["triage"] == "REVIEW", by_host["127.0.0.1:9999"]
print("WEBSCANS_SEED_TRIAGE_OK")
"""
    r = _run_py_blocked(code, work)
    assert r.returncode == 0, f"STDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    assert "WEBSCANS_SEED_TRIAGE_OK" in r.stdout


def test_b03_optional_step_failure_never_fails_scan(tmp_path):
    """A failing optional step (seed / triage) logs and continues without aborting the pipeline."""
    work = tmp_path / "ultra"
    import shutil
    shutil.copytree(ULTRA, work, ignore=shutil.ignore_patterns("webscans", ".live_sessions", "exports", "campaigns", ".env*", "__pycache__"))
    (work / "webscans").mkdir(parents=True, exist_ok=True)
    # Break discovery_seed.py to exit 2; pipeline_steps --only seed must still exit 0 (optional=True)
    (work / "discovery_seed.py").write_text("import sys; sys.exit(2)\n", encoding="utf-8")
    (work / "webscans" / "webscan_opt-aliases.txt").write_text("janedoee\n", encoding="utf-8")
    r = subprocess.run(
        [sys.executable, "pipeline_steps.py", "--name", "Jane Doe", "--slug", "janedoee",
         "--prefix", "webscans/webscan_opt", "--aliases-file", "webscans/webscan_opt-aliases.txt",
         "--strong", "janedoee", "--only", "seed"],
        cwd=str(work), capture_output=True, text=True, timeout=15,
    )
    assert r.returncode == 0, f"optional step failure aborted pipeline: rc={r.returncode}\n{r.stderr}"
