"""Regression tests (NJC BUG B02): adapter_leakgallery crawls discovered old_usernames within max_profiles & pacing."""
import importlib.util
import json
import pathlib
import sys
import types

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_lc():
    saved_mods = {k: sys.modules.get(k) for k in ("netloc", "fetch_common", "leak_crawler")}
    saved_path = list(sys.path)
    try:
        sys.path.insert(0, str(ULTRA))
        for k in ("netloc", "fetch_common", "leak_crawler"):
            sys.modules.pop(k, None)
        for k in ("netloc", "fetch_common", "leak_crawler"):
            spec = importlib.util.spec_from_file_location(k, ULTRA / f"{k}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[k] = mod
            spec.loader.exec_module(mod)
        return sys.modules["leak_crawler"]
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_b02_leakgallery_crawls_old_usernames_bounded_by_max_profiles(monkeypatch):
    """Fails on main: slugs.add(old) mutates a set after sorted(slugs)[:max_profiles] was snapshotted."""
    lc = _load_lc()
    api_calls = []

    def fake_fetch(url, timeout=15, retries=2, hdrs=None):
        if "leakgallery.com/search/" in url:
            return 200, url, '<html><script id="ng-state">{"models":[{"username":"janedoee"}]}</script></html>'
        if "api.leakgallery.com/profile/" in url:
            api_calls.append(url)
            slug = url.split("/profile/", 1)[1].split("/", 1)[0]
            if slug == "janedoee":
                return 200, url, json.dumps({
                    "mediaCount": 1,
                    "profile": {"username": "janedoee", "old_usernames": "formerhandle, JANEDOEE, old_two"},
                    "medias": [{"id": 10, "file_path": "content/janedoee/a.jpg"}],
                })
            if slug == "formerhandle":
                return 200, url, json.dumps({
                    "mediaCount": 1,
                    "profile": {"username": "formerhandle", "old_usernames": "third_over_cap"},
                    "medias": [{"id": 20, "file_path": "content/formerhandle/b.jpg"}],
                })
            if slug == "old_two":
                return 200, url, json.dumps({"mediaCount": 0, "profile": {}, "medias": []})
        return 404, url, "{}"

    monkeypatch.setattr(lc, "fetch", fake_fetch)
    args = types.SimpleNamespace(timeout=5, max_profiles=3, max_media=2000)
    out = lc.adapter_leakgallery("leakgallery.com", {}, ["janedoee"], args)

    assert "janedoee" in out["slugs"]
    assert "formerhandle" in out["slugs"], f"old_username dropped: slugs={out['slugs']}"
    assert "https://cdn.leakgallery.com/content/formerhandle/b.jpg" in out["media"]
    assert "https://leakgallery.com/formerhandle/20" in out["pages"]
    # Bounded by max_profiles=3 (janedoee, formerhandle, old_two); case-dup JANEDOEE skipped; third_over_cap capped
    assert len(api_calls) == 3, f"expected 3 bounded API calls, got {len(api_calls)}: {api_calls}"
    assert all("third_over_cap" not in u for u in api_calls)
    assert all("JANEDOEE" not in u for u in api_calls)


def test_b02_leakgallery_preserves_per_host_throttle(monkeypatch):
    """Per-host politeness throttling via fetch() -> _throttle() remains active for old_username requests."""
    lc = _load_lc()
    throttled = []
    monkeypatch.setattr(lc, "_throttle", lambda host: throttled.append(host))
    monkeypatch.setattr(
        lc.fetch_common, "http_get",
        lambda url, timeout=15, extra_headers=None, max_bytes=None: (
            (200, url, json.dumps({
                "mediaCount": 1,
                "profile": {"username": "janedoee", "old_usernames": "formerhandle"},
                "medias": [{"id": 1, "file_path": "content/janedoee/a.jpg"}],
            }))
            if "api.leakgallery.com/profile/janedoee" in url
            else (200, url, json.dumps({
                "mediaCount": 1,
                "profile": {"username": "formerhandle", "old_usernames": ""},
                "medias": [{"id": 2, "file_path": "content/formerhandle/b.jpg"}],
            }))
            if "api.leakgallery.com/profile/formerhandle" in url
            else (404, url, "")
        ),
    )
    args = types.SimpleNamespace(timeout=5, max_profiles=8, max_media=2000)
    out = lc.adapter_leakgallery("leakgallery.com", {}, ["janedoee"], args)
    assert "formerhandle" in out["slugs"]
    assert throttled.count("api.leakgallery.com") == 2
