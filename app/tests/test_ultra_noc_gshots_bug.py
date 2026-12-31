"""Guards (NOC BUG): build_google_shots does not reload tile sources twice or over-fetch past limit."""
import importlib.util
import json
import pathlib
import sys
import types

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_gshots():
    saved = {k: sys.modules.get(k) for k in ("netloc", "leak_evidence", "playwright", "playwright.sync_api", "build_google_shots")}
    saved_path = list(sys.path)
    try:
        sys.path.insert(0, str(ULTRA))
        for k in ("netloc", "leak_evidence", "build_google_shots"):
            sys.modules.pop(k, None)
        pw = types.ModuleType("playwright")
        pw_sync = types.ModuleType("playwright.sync_api")
        pw_sync.sync_playwright = None
        sys.modules["playwright"] = pw
        sys.modules["playwright.sync_api"] = pw_sync

        for k in ("netloc", "leak_evidence"):
            spec = importlib.util.spec_from_file_location(k, ULTRA / f"{k}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[k] = mod
            spec.loader.exec_module(mod)

        spec = importlib.util.spec_from_file_location("build_google_shots", ULTRA / "build_google_shots.py")
        bgs = importlib.util.module_from_spec(spec)
        sys.modules["build_google_shots"] = bgs
        spec.loader.exec_module(bgs)
        return bgs
    finally:
        sys.path[:] = saved_path
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_gshots_main_does_not_reload_gallery_twice(tmp_path, monkeypatch):
    bgs = _load_gshots()
    cse = tmp_path / "demo.cse.json"
    cse.write_text(json.dumps({"query": '"janedoee" leaks', "google_total": "100", "sites": [{"domain": "a.example"}], "images": []}))
    gal = tmp_path / "demo_gallery.txt"
    img = tmp_path / "t.jpg"
    img.write_bytes(b"\xff\xd8\xff" + b"\x00" * 100)
    gal.write_text(f"{img}|a.example\n")

    gal_calls = [0]
    orig_tfg = bgs.tiles_from_gallery

    def counting_tfg(*a, **kw):
        gal_calls[0] += 1
        return orig_tfg(*a, **kw)

    class DummyPage:
        def set_content(self, *a, **kw): pass
        def wait_for_timeout(self, *a, **kw): pass
        def screenshot(self, path, **kw): pathlib.Path(path).write_bytes(b"png")

    class DummyBrowser:
        def new_page(self, **kw): return DummyPage()
        def close(self): pass

    class DummyPW:
        def __enter__(self):
            return types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda: DummyBrowser()))
        def __exit__(self, *a): pass

    monkeypatch.setattr(bgs, "tiles_from_gallery", counting_tfg)
    monkeypatch.setattr(bgs, "sync_playwright", lambda: DummyPW())
    monkeypatch.setattr(bgs, "_favicon_uri", lambda h, embed=True: None)
    monkeypatch.setattr(sys, "argv", [
        "build_google_shots.py", "--cse", str(cse), "--out-dir", str(tmp_path / "out"),
        "--gallery-file", str(gal), "--image-queries", "1", "--per-domain-min", "0",
    ])
    bgs.main()
    assert gal_calls[0] == 1, f"expected tiles_from_gallery called once, got {gal_calls[0]}"


def test_tiles_from_crawl_does_not_fetch_past_limit(tmp_path, monkeypatch):
    bgs = _load_gshots()
    crawl = tmp_path / "c.crawl.json"
    media = [f"https://a.example/img/janedoee-{i}.jpg" for i in range(40)]
    crawl.write_text(json.dumps([{"domain": "a.example", "media": media, "pages": []}]))

    fetched = []

    def fake_fetch(item):
        fetched.append(item[0])
        return {"data": f"data:image/jpeg;base64,{item[0]}", "title": "Leaked", "host": item[1]}

    monkeypatch.setattr(bgs, "_fetch_media_tile", fake_fetch)
    tiles = bgs.tiles_from_crawl(str(crawl), ["janedoee"], ["a.example"], limit=5)
    assert len(tiles) == 5
    assert len(fetched) == 5, f"expected 5 fetches when all 5 succeed (no blind 2x over-fetch), got {len(fetched)}"
