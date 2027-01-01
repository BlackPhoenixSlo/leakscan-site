"""Discovery seeds only add: never displace the crawl's own slugs, never another model, bounded, not cached.
Plus the stdlib anchor parser on broken HTML."""
import pathlib
import subprocess
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _run(code, *argv):
    r = subprocess.run([sys.executable, "-c", code, *argv], cwd=str(ULTRA), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_seeds_only_add_and_stay_out_of_the_cache(tmp_path):
    _run(r"""
import json, sys, leak_crawler as lc
td = sys.argv[1]
asked = []
def http_get(url, timeout=15, extra_headers=None, max_bytes=0):
    asked.append(url)
    s = url.split("nudostar.tv/models/")[-1].split("/")[0].split("?")[0]
    return 200, url, f"<h1>{s}</h1><img src='https://nudostar.tv/m/{s}-1.jpg'>" + "x" * 400
lc.fetch_common.http_get = http_get
json.dump({"nudostar.tv": [f"janedoee-{i}" for i in range(1, 21)] + ["notjanedoee-58", "janedoee-eva-9", "janedoeex"], "junk": 5},
          open(td + "/seed.json", "w"))
json.dump({}, open(td + "/cache.json", "w"))
sys.argv = ["leak_crawler.py", "janedoee", "--domains", "nudostar.tv", "--out", td + "/c", "--politeness", "0",
            "--seed-slugs", td + "/seed.json", "--slug-cache", td + "/cache.json", "--max-profiles", "1", "--max-pages", "1"]
lc.main()
slugs = json.load(open(td + "/c.json"))[0]["slugs"]
assert slugs == ["janedoee", "janedoee-20", "janedoee-19", "janedoee-18", "janedoee-17"], slugs
assert not [u for u in asked if "notjanedoee" in u or "eva" in u or "janedoeex" in u]
assert json.load(open(td + "/cache.json")) == {"nudostar.tv": ["janedoee"]}
""", str(tmp_path))


def test_hanging_seed_stops_at_the_budget(tmp_path):
    _run(r"""
import json, sys, leak_crawler as lc
td = sys.argv[1]
asked = []
def http_get(url, timeout=15, extra_headers=None, max_bytes=0):
    asked.append(url)
    if 'janedoee-' in url: lc.time.sleep(.3)
    return (0, url, "") if "janedoee-" in url else (200, url, "<h1>janedoee</h1><img src='https://nudostar.tv/m/janedoee-a.jpg'>" + "x" * 400)
lc.fetch_common.http_get = http_get
lc.SEED_BUDGET = .2
json.dump({"nudostar.tv": ["janedoee-1", "janedoee-2", "janedoee-3"]}, open(td + "/seed.json", "w"))
sys.argv = ["leak_crawler.py", "janedoee", "--domains", "nudostar.tv", "--out", td + "/c", "--politeness", "0",
            "--seed-slugs", td + "/seed.json", "--no-slug-cache", "--max-pages", "1"]
lc.main()
assert len({u for u in asked if "janedoee-" in u}) == 1, asked
""", str(tmp_path))


def test_anchor_parser_on_broken_html():
    _run(r"""
import time, slug_probe as sp
U = "https://site01.example/search/janedoee"
t = {x["slug"]: x["title"] for x in sp.extract_tiles(U, '<a href="/video/301/one-two-x">Outer <a href="/video/302/three-four-x">In</a> tail</a>'
     '<table><tr><td><a href="/video/303/five-six-x">A</td><td>Jane Doee</td></tr></table>'
     '<a href="http://[x/video/1/bad-one-x">b</a><a href="/video/304/first-x" href="/video/305/second-x">D</a>')}
assert t == {"one-two-x": "Outer", "three-four-x": "In", "five-six-x": "A", "first-x": "D"}, t
t0 = time.time()
assert len(sp.extract_tiles(U, "".join(f'<a href="/video/{i}/a-b-c">t ' for i in range(1000, 21000)))) == 20000
assert time.time() - t0 < 5
""")
