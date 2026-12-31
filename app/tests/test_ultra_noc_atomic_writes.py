"""Guards (NOC BUG): live-read JSON/text/image writes are atomic, load_crawl/asset_bytes survive transient errors, and ScanJob cleans leftover *.tmp.*."""
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
ULTRA = ROOT / "ultra"


def _load_ultra(names, extra_modules=None):
    all_names = list(names) + list((extra_modules or {}).keys())
    saved_mods = {k: sys.modules.get(k) for k in all_names}
    saved_path = list(sys.path)
    loaded = {}
    try:
        sys.path.insert(0, str(ULTRA))
        for k, mod in (extra_modules or {}).items():
            sys.modules[k] = mod
        for k in names:
            sys.modules.pop(k, None)
        for k in names:
            spec = importlib.util.spec_from_file_location(k, ULTRA / f"{k}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[k] = mod
            spec.loader.exec_module(mod)
            loaded[k] = mod
        return loaded
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def _make_skin_jpeg(w=240, h=240) -> bytes:
    im = Image.new("RGB", (w, h))
    px = im.load()
    for y in range(h):
        for x in range(w):
            v = ((x * 31 + y * 17) ^ (x * y)) & 31
            px[x, y] = (205 + (v % 25), 150 + ((v * 3) % 25), 115 + ((v * 5) % 20))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def _fake_playwright_modules(png_bytes: bytes):
    """Fake playwright.sync_api: writing directly when `path=` is given preserves inode (catches non-atomic)."""
    class _FakePage:
        def set_content(self, html_str, wait_until=None):
            pass

        def wait_for_timeout(self, ms):
            pass

        def screenshot(self, path=None, **kwargs):
            if path is not None:
                with open(path, "wb") as fh:
                    fh.write(png_bytes)
                return None
            return png_bytes

    class _FakeBrowser:
        def new_page(self, **kwargs):
            return _FakePage()

        def close(self):
            pass

    class _FakePW:
        def __init__(self):
            self.chromium = types.SimpleNamespace(launch=lambda: _FakeBrowser())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    pw_pkg = types.ModuleType("playwright")
    pw_sync = types.ModuleType("playwright.sync_api")
    pw_sync.sync_playwright = lambda: _FakePW()
    pw_pkg.sync_api = pw_sync
    return {"playwright": pw_pkg, "playwright.sync_api": pw_sync}


def test_load_crawl_keeps_last_good_snapshot_on_truncated_file(tmp_path):
    mods = _load_ultra(("live_stream_site",))
    ls = mods["live_stream_site"]
    cp = tmp_path / "webscan_test.crawl.json"
    recs = [{"domain": "fapello.com", "media": [f"https://fapello.com/m/{i}.jpg" for i in range(50)], "pages": []}]
    cp.write_text(json.dumps(recs), encoding="utf-8")

    first = ls.load_crawl(str(cp))
    assert len(first) == 1 and len(first[0]["media"]) == 50

    # Simulate a truncated mid-write overwrite with a newer mtime
    cp.write_text('[{"domain": "fapello.com", "media": ["https://fapello', encoding="utf-8")
    os.utime(cp, (time.time() + 2, time.time() + 2))
    during_trunc = ls.load_crawl(str(cp))
    assert len(during_trunc) == 1 and len(during_trunc[0]["media"]) == 50, (
        f"load_crawl dropped to {during_trunc!r} on transient truncated JSON"
    )


def test_leak_crawler_atomic_checkpoint_never_exposes_truncated_or_shorter_crawl(tmp_path):
    mods = _load_ultra(("fetch_common", "leak_crawler", "live_stream_site"))
    lc = mods["leak_crawler"]
    ls = mods["live_stream_site"]
    assert hasattr(lc, "_write_json_atomic"), "leak_crawler must write crawl.json atomically via os.replace"

    cp = tmp_path / "webscan_race.crawl.json"

    def _make_payload(n_domains):
        return [
            {
                "domain": f"site{i}.example",
                "media": [f"https://site{i}.example/janedoee/img-{k}.jpg" for k in range(120)],
                "pages": [f"https://site{i}.example/janedoee/{k}/" for k in range(40)],
            }
            for i in range(n_domains)
        ]

    lc._write_json_atomic(str(cp), _make_payload(5), indent=2, ensure_ascii=False)

    stop = threading.Event()
    saw_drop = []
    reads = [0]

    def reader():
        max_raw = 0
        max_loaded = 0
        while not stop.is_set():
            try:
                with open(cp, encoding="utf-8") as fh:
                    d = json.load(fh)
                n = sum(len(r.get("media") or []) for r in d)
                if n == 0 or n < max_raw:
                    saw_drop.append(f"raw_drop:{max_raw}->{n}")
                max_raw = max(max_raw, n)
            except Exception as e:
                saw_drop.append(f"{type(e).__name__}: {e}")
            loaded = ls.load_crawl(str(cp))
            nl = sum(len(r.get("media") or []) for r in loaded)
            if nl == 0 or nl < max_loaded:
                saw_drop.append(f"load_crawl_drop:{max_loaded}->{nl}")
            max_loaded = max(max_loaded, nl)
            reads[0] += 1

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        for step in range(5, 35):
            lc._write_json_atomic(str(cp), _make_payload(step), indent=2, ensure_ascii=False)
    finally:
        stop.set()
        th.join(timeout=5)

    assert reads[0] > 0
    assert not saw_drop, f"concurrent reader saw empty/shorter crawl.json: {saw_drop[:5]}"
    assert not list(tmp_path.glob("*.tmp.*")), "leftover .tmp files after atomic writes"


def test_asset_bytes_does_not_cache_failed_decode(tmp_path):
    mods = _load_ultra(("live_stream_site",))
    ls = mods["live_stream_site"]
    img_path = tmp_path / "tile.jpg"
    img_path.write_bytes(b"\xff\xd8\xfftruncated-not-a-valid-jpeg")

    ct1, data1 = ls.asset_bytes(str(img_path), ".jpg", 120)
    assert data1 == b"\xff\xd8\xfftruncated-not-a-valid-jpeg"

    # Now replace with a valid 400x300 JPEG; asset_bytes must decode and resize instead of serving cached garbage.
    valid_jpg = _make_skin_jpeg(400, 300)
    tmp_jpg = tmp_path / "tile.jpg.tmp.1"
    tmp_jpg.write_bytes(valid_jpg)
    os.replace(tmp_jpg, img_path)

    ct2, data2 = ls.asset_bytes(str(img_path), ".jpg", 120)
    assert ct2 == "image/jpeg"
    im = Image.open(io.BytesIO(data2))
    assert im.size[0] == 120, f"failed decode was cached; got {len(data2)}B instead of 120px JPEG"


def test_scanjob_finally_cleans_leftover_tmp_files(tmp_path, monkeypatch):
    mods = _load_ultra(("live_stream_site",))
    ls = mods["live_stream_site"]
    assert hasattr(ls, "_cleanup_scan_tmps"), "live_stream_site must clean leftover *.tmp.* files in ScanJob._run finally"
    monkeypatch.setattr(ls, "HERE", str(tmp_path))

    prefix = "webscans/webscan_deadbeef"
    (tmp_path / "webscans").mkdir(parents=True)
    (tmp_path / f"{prefix}_gallery_imgs").mkdir(parents=True)
    (tmp_path / f"{prefix}_images").mkdir(parents=True)
    (tmp_path / "exports" / f"{prefix}_latest").mkdir(parents=True)

    keep = tmp_path / f"{prefix}.crawl.json"
    keep.write_text("[]", encoding="utf-8")
    leftovers = [
        tmp_path / f"{prefix}.crawl.json.tmp.1234",
        tmp_path / f"{prefix}.cse.json.tmp.1234",
        tmp_path / f"{prefix}_gallery_imgs" / "site.jpg.tmp.1234",
        tmp_path / f"{prefix}_images" / "google_images_1.png.tmp.1234",
        tmp_path / "exports" / f"{prefix}_latest" / "metadata.jsonl.tmp.1234",
    ]
    for p in leftovers:
        p.write_text("partial", encoding="utf-8")

    # Exercise ScanJob._run's finally block directly via an early cancelled/failing run
    job = ls.ScanJob()
    job._cancelled = True
    job._no_variations = True
    monkeypatch.setattr(ls, "_wipe_webscan_scratch", lambda _p: None)
    monkeypatch.setattr(ls, "_find_mega", lambda *_a, **_kw: None)
    job._run("janedoee", [], prefix, on_done=None, on_release=None)

    assert keep.exists(), "real scan file must not be removed"
    still = [str(p) for p in leftovers if p.exists()]
    assert not still, f"ScanJob._run finally left *.tmp.* files behind: {still}"


def test_all_live_read_writers_replace_atomically_via_new_inode(tmp_path, monkeypatch):
    # 1) clean_crawl.py & export_dmca.py (metadata.jsonl + chunked live_for_dmca_form.txt)
    raw_cp = tmp_path / "webscan_x.crawl.json"
    clean_cp = tmp_path / "webscan_x.crawl.clean.json"
    clean_cp.write_text("[]", encoding="utf-8")
    clean_old_ino = os.stat(clean_cp).st_ino

    recs = [{
        "domain": "fapello.com",
        "slugs": ["janedoee"],
        "pages": ["https://fapello.com/janedoee/1/"],
        "media": ["https://fapello.com/content/janedoee/janedoee-1.jpg"],
        "media_pairs": [["https://fapello.com/content/janedoee/janedoee-1.jpg", "https://fapello.com/janedoee/1/"]],
    }]
    raw_cp.write_text(json.dumps(recs), encoding="utf-8")

    r1 = subprocess.run(
        [sys.executable, str(ULTRA / "clean_crawl.py"), str(raw_cp), str(clean_cp), "--strong", "janedoee"],
        capture_output=True, text=True, timeout=15,
    )
    assert r1.returncode == 0, r1.stderr
    assert os.stat(clean_cp).st_ino != clean_old_ino, "clean_crawl.py overwrote in place instead of os.replace"
    assert not list(tmp_path.glob("*.tmp.*"))

    out_dir = tmp_path / "exports"
    ex_latest = out_dir / "janedoee_latest"
    ex_latest.mkdir(parents=True)
    meta = ex_latest / "metadata.jsonl"
    likely_txt = ex_latest / "live_for_dmca_form.txt"
    meta.write_text("{}\n", encoding="utf-8")
    likely_txt.write_text("old\n", encoding="utf-8")
    meta_old_ino = os.stat(meta).st_ino
    likely_old_ino = os.stat(likely_txt).st_ino

    r2 = subprocess.run(
        [sys.executable, str(ULTRA / "export_dmca.py"), "--crawl", str(clean_cp),
         "--name", "janedoee", "--slug", "janedoee", "--strong", "janedoee", "--out-dir", str(out_dir)],
        capture_output=True, text=True, timeout=15,
    )
    assert r2.returncode == 0, r2.stderr
    assert os.stat(meta).st_ino != meta_old_ino, "export_dmca metadata.jsonl overwritten in place"
    assert os.stat(likely_txt).st_ino != likely_old_ino, "export_dmca chunked txt overwritten in place"
    assert not list(ex_latest.glob("*.tmp.*"))

    # 2) build_gallery.py (both gallery.txt AND downloaded .jpg image)
    skin_jpg = _make_skin_jpeg(240, 240)

    class _ImgHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(skin_jpg)))
            self.end_headers()
            self.wfile.write(skin_jpg)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ImgHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        gal_crawl = tmp_path / "gal.crawl.json"
        gal_crawl.write_text(json.dumps([{
            "domain": "fapello.com",
            "pages": [],
            "media": [f"http://127.0.0.1:{port}/janedoee/photo{i}.jpg" for i in range(1, 7)],
        }]), encoding="utf-8")
        gal_cache = tmp_path / "gal_imgs"
        gal_cache.mkdir()
        gal_img = gal_cache / "127-0-0-1.jpg"
        gal_img.write_bytes(b"old")
        gal_img_old_ino = os.stat(gal_img).st_ino
        gal_txt = tmp_path / "gal.txt"
        gal_txt.write_text("old\n", encoding="utf-8")
        gal_txt_old_ino = os.stat(gal_txt).st_ino

        r3 = subprocess.run(
            [sys.executable, str(ULTRA / "build_gallery.py"), "--crawl", str(gal_crawl),
             "--strong", "janedoee", "--out", str(gal_txt), "--cache", str(gal_cache)],
            capture_output=True, text=True, timeout=15,
        )
        assert r3.returncode == 0, r3.stderr
        assert gal_img.stat().st_size > 100, f"build_gallery did not write {gal_img}: {r3.stdout}"
        assert os.stat(gal_img).st_ino != gal_img_old_ino, "build_gallery.py wrote JPEG in place"
        assert os.stat(gal_txt).st_ino != gal_txt_old_ino, "build_gallery.py wrote gallery.txt in place"
        assert not list(gal_cache.glob("*.tmp.*"))
    finally:
        srv.shutdown()
        srv.server_close()

    # 3) build_cse.py (early + final cse.json and cse.raw.json)
    mods_cse = _load_ultra(("cse_scanner", "build_cse"))
    bc = mods_cse["build_cse"]
    monkeypatch.setattr(bc.cse_scanner, "cse_image_search", lambda *a, **kw: [])
    monkeypatch.setattr(bc.cse_scanner, "cse_search_wide", lambda *a, **kw: ([], 0))
    monkeypatch.setattr(bc.cse_scanner, "calls_spent", lambda: 0)
    cse_out = tmp_path / "x.cse.json"
    cse_raw = tmp_path / "x.cse.raw.json"
    cse_out.write_text("{}", encoding="utf-8")
    cse_raw.write_text("{}", encoding="utf-8")
    cse_old_ino = os.stat(cse_out).st_ino
    cse_raw_old_ino = os.stat(cse_raw).st_ino
    monkeypatch.setattr(sys, "argv", [
        "build_cse.py", "--name", "janedoee", "--strong", "janedoee", "--out", str(cse_out),
    ])
    bc.main()
    assert os.stat(cse_out).st_ino != cse_old_ino, "build_cse.py wrote cse.json in place"
    assert os.stat(cse_raw).st_ino != cse_raw_old_ino, "build_cse.py wrote cse.raw.json in place"
    assert not list(tmp_path.glob("*.tmp.*"))

    # 4) build_google_shots.py (shoot() PNG + shots.json) & build_linkcards.py (PNG + linkcards.json)
    png_buf = io.BytesIO()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(png_buf, "PNG")
    fake_png = png_buf.getvalue()
    pw_mods = _fake_playwright_modules(fake_png)

    mods_gs = _load_ultra(("build_google_shots",), extra_modules=pw_mods)
    bgs = mods_gs["build_google_shots"]
    gs_dir = tmp_path / "gs_out"
    gs_dir.mkdir()
    gs_png = gs_dir / "google_images_1.png"
    gs_json = gs_dir / "shots.json"
    gs_png.write_bytes(b"old")
    gs_json.write_text("[]", encoding="utf-8")
    gs_png_old_ino = os.stat(gs_png).st_ino
    gs_json_old_ino = os.stat(gs_json).st_ino
    gs_cse = tmp_path / "gs.cse.json"
    import base64
    b64_jpg = "data:image/jpeg;base64," + base64.b64encode(skin_jpg).decode("ascii")
    gs_cse.write_text(json.dumps({
        "query": "janedoee",
        "google_total": 100,
        "sites": [{"domain": "fapello.com", "occ": 1}],
        "images": [b64_jpg],
        "img_meta": [{"data": b64_jpg, "host": "fapello.com", "title": "janedoee"}],
    }), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "build_google_shots.py", "--cse", str(gs_cse), "--out-dir", str(gs_dir), "--image-queries", "1",
    ])
    bgs.main()
    assert os.stat(gs_png).st_ino != gs_png_old_ino, "build_google_shots.shoot wrote PNG in place"
    assert os.stat(gs_json).st_ino != gs_json_old_ino, "build_google_shots wrote shots.json in place"
    assert gs_png.read_bytes() == fake_png
    assert not list(gs_dir.glob("*.tmp.*"))

    mods_lc = _load_ultra(("build_linkcards",), extra_modules=pw_mods)
    blc = mods_lc["build_linkcards"]
    scan_json = tmp_path / "scan.json"
    scan_json.write_text(
        json.dumps([{"domain": "fapello.com", "url": "https://fapello.com/janedoee/", "hit": True, "occurrences": 5}]),
        encoding="utf-8",
    )
    lc_dir = tmp_path / "lc_out"
    lc_dir.mkdir()
    lc_png = lc_dir / "linkcard_1.png"
    lc_json = lc_dir / "linkcards.json"
    lc_png.write_bytes(b"old")
    lc_json.write_text("[]", encoding="utf-8")
    lc_png_old_ino = os.stat(lc_png).st_ino
    lc_json_old_ino = os.stat(lc_json).st_ino
    monkeypatch.setattr(sys, "argv", [
        "build_linkcards.py", "--scan", str(scan_json), "--name", "janedoee", "--out-dir", str(lc_dir), "--cards", "1",
    ])
    blc.main()
    assert os.stat(lc_png).st_ino != lc_png_old_ino, "build_linkcards.py wrote PNG in place"
    assert os.stat(lc_json).st_ino != lc_json_old_ino, "build_linkcards.py wrote linkcards.json in place"
    assert not list(lc_dir.glob("*.tmp.*"))

    # 5) live_stream_site._write_real_aliases & _persist_session
    mods_ls = _load_ultra(("live_stream_site",))
    ls = mods_ls["live_stream_site"]
    monkeypatch.setattr(ls, "HERE", str(tmp_path))
    monkeypatch.setattr(ls, "SESS_DIR", str(tmp_path / ".live_sessions"))
    ra_path = tmp_path / "webscan_z.real_aliases.txt"
    ra_path.write_text("old\n", encoding="utf-8")
    ra_old_ino = os.stat(ra_path).st_ino
    ls._write_real_aliases("webscan_z", ["janedoee", "jane.doe"])
    assert os.stat(ra_path).st_ino != ra_old_ino, "_write_real_aliases wrote in place"

    (tmp_path / ".live_sessions").mkdir(exist_ok=True)
    sess_path = tmp_path / ".live_sessions" / "slug1.json"
    sess_path.write_text("{}", encoding="utf-8")
    sess_old_ino = os.stat(sess_path).st_ino
    sess = types.SimpleNamespace(slug="slug1", handle="janedoee", aliases=["janedoee"], prefix="webscan_z", created=1.0)
    ls._persist_session(sess)
    assert os.stat(sess_path).st_ino != sess_old_ino, "_persist_session wrote in place"
    assert not list(tmp_path.rglob("*.tmp.*"))
