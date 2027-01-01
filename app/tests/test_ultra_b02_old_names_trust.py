"""Old leakgallery names: only the scanned handle's own profile vouches for them, they never cost a link
main finds, and they stay on leakgallery."""
import pathlib
import subprocess
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"

PRE = r"""
import json, sys, types, leak_crawler as lc
asked = []
def site(P, search, redirect={}):
    def http_get(url, timeout=15, extra_headers=None, max_bytes=0):
        asked.append(url)
        if "leakgallery.com/search/" in url:
            return 200, url, '<script id="ng-state">%s</script>' % json.dumps([{"username": u} for u in search])
        if "/profile/" not in url: return 404, url, ""
        s = url.split("/profile/")[1].split("/"); k = redirect.get(s[0], s[0]); p = int(s[1]) if len(s) > 1 else 1
        if k not in P: return 404, url, "{}"
        old, n = P[k]; ids = list(range(n))[(p - 1) * 20:p * 20]
        return 200, url, json.dumps({"mediaCount": n, "profile": {"username": k, "old_usernames": old},
                                     "medias": [{"id": i + 1, "file_path": f"c/{k}/{i}.jpg"} for i in ids]})
    lc.fetch_common.http_get = http_get
def run(aliases, mm=2000):
    return lc.adapter_leakgallery("leakgallery.com", {}, aliases, types.SimpleNamespace(timeout=5, max_profiles=8, max_media=mm))
"""


def _run(code, *argv):
    r = subprocess.run([sys.executable, "-c", PRE + code, *argv], cwd=str(ULTRA), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_who_vouches_for_an_old_name():
    _run(r"""
site({"janedoee": ("formerhandle", 5), "formerhandle": ("strangerone", 5), "strangerone": ("", 5),
      "janedoer": ("strangertwo", 5), "strangertwo": ("", 5)}, ["janedoee", "janedoer"])
o = run(["janedoee"])
assert o["slugs"] == ["janedoee", "janedoer", "formerhandle"] and o["old_slugs"] == ["formerhandle"], o["slugs"]
site({"janedoee": ("formerhandle", 5)}, ["janedoee"], {"formerhandle": "janedoee"})
o = run(["janedoee"])
assert o["slugs"] == ["janedoee"] and len(o["pages"]) == 5, o
""")


def test_every_profile_main_walks_is_still_walked_past_max_media():
    _run(r"""
site({"jane.doe": ("oldone", 90), "janedoee": ("", 30), "oldone": ("", 30)}, ["jane.doe", "janedoee"])
o = run(["jane.doe", "janedoee"], mm=50)
assert o["slugs"] == ["jane.doe", "janedoee"] and len(o["media"]) == 80, (o["slugs"], len(o["media"]))
""")


def test_old_names_stay_on_leakgallery(tmp_path):
    _run(r"""
site({"janedoee": ("formerhandle", 5), "formerhandle": ("", 5)}, ["janedoee"])
sys.argv = ["leak_crawler.py", "janedoee", "--domains", "leakgallery.com,nudostar.tv", "--out", sys.argv[1] + "/c",
            "--politeness", "0", "--no-slug-cache", "--expand"]
lc.main()
assert any("api.leakgallery.com/profile/formerhandle" in u for u in asked)
assert not [u for u in asked if "nudostar.tv" in u and "formerhandle" in u]
""", str(tmp_path))
