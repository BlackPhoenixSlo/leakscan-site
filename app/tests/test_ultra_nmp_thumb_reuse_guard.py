"""Guard tests (NMP): single-flight thumbnail generation, and atomic bounded disk reuse across restarts."""
import concurrent.futures
import io
import os
import sys
import threading
import time
import urllib.request

from PIL import Image, features as pil_features

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def _make_jpg(size=(900, 675), color=(140, 80, 190)):
    im = Image.new("RGB", size, color)
    px = im.load()
    for y in range(0, size[1], 12):
        for x in range(0, size[0], 12):
            px[x, y] = ((color[0] + x) % 255, (color[1] + y) % 255, (color[2] + x + y) % 255)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def test_asset_bytes_singleflight_and_disk_reuse_across_ram_clear(tmp_path, monkeypatch):
    """Fails on base: 8 concurrent /asset requests encode 8x and clearing RAM cache regenerates instead of reusing disk."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))

    src = root / "webscans" / "gal01.jpg"
    src.write_bytes(_make_jpg((1000, 750)))

    with L._thumb_lock:
        L._thumb_cache.clear()

    saves = {"n": 0}
    orig_open = L._PILImage.open
    barrier = threading.Barrier(8, timeout=5)

    def slow_open(*a, **kw):
        saves["n"] += 1
        time.sleep(0.06)
        return orig_open(*a, **kw)

    monkeypatch.setattr(L._PILImage, "open", slow_open)

    def worker():
        barrier.wait()
        return L.asset_bytes(str(src), ".jpg", 420, accept_webp=pil_features.check("webp"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        res = [f.result() for f in [ex.submit(worker) for _ in range(8)]]

    assert all(ct in ("image/webp", "image/jpeg") and len(b) > 100 for ct, b in res)
    assert len({b for _, b in res}) == 1
    assert saves["n"] == 1, f"expected 1 Pillow decode for 8 concurrent callers, got {saves['n']}"

    # Simulate server restart (empty RAM cache): must reuse disk cache with 0 Pillow decodes!
    with L._thumb_lock:
        L._thumb_cache.clear()
    ct2, b2 = L.asset_bytes(str(src), ".jpg", 420, accept_webp=pil_features.check("webp"))
    assert ct2 == res[0][0] and b2 == res[0][1]
    assert saves["n"] == 1, f"expected 0 Pillow decodes after restart (disk hit), got {saves['n'] - 1}"

    # Replacing the source file must invalidate disk cache and regenerate
    src.write_bytes(_make_jpg((1000, 750), color=(20, 210, 40)))
    st = os.stat(src)
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    with L._thumb_lock:
        L._thumb_cache.clear()
    ct3, b3 = L.asset_bytes(str(src), ".jpg", 420, accept_webp=pil_features.check("webp"))
    assert b3 != b2 and saves["n"] == 2


def test_fetch_remote_thumb_singleflight_coalesces_concurrent_requests(monkeypatch):
    """Fails on base: 8 concurrent /media requests for the same URL fetch upstream 8x and encode 8x."""
    L = _load_ultra()
    jpg = _make_jpg((600, 800))
    fetches = {"n": 0}
    lock = threading.Lock()
    barrier = threading.Barrier(8, timeout=5)

    class FakeResp:
        headers = {"Content-Type": "image/jpeg"}
        def read(self, n=-1): return jpg
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def slow_urlopen(req, timeout=8):
        with lock:
            fetches["n"] += 1
        time.sleep(0.06)
        return FakeResp()

    monkeypatch.setattr(L, "_blocked_media_host", lambda host: False)
    monkeypatch.setattr(L, "_open_media", slow_urlopen)
    with L._media_lock:
        L._media_cache.clear()

    url = "https://site01.example/media/nmp-singleflight-8way.jpg"

    def worker():
        barrier.wait()
        return L.fetch_remote_thumb(url, 360, accept_webp=False)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        res = [f.result() for f in [ex.submit(worker) for _ in range(8)]]

    assert all(ct == "image/jpeg" and len(b) > 100 for ct, b in res)
    assert len({b for _, b in res}) == 1
    assert fetches["n"] == 1, f"expected 1 upstream fetch for 8 concurrent callers, got {fetches['n']}"


def test_disk_thumb_cache_is_bounded_and_tall_images_keep_their_width(tmp_path, monkeypatch):
    """Fails on base: no disk cache. Tiles are object-fit:cover, so a tall strip needs its full width to stay sharp."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))
    assert hasattr(L, "_DISK_THUMB_MAX_FILES")
    monkeypatch.setattr(L, "_DISK_THUMB_MAX_FILES", 4)

    with L._thumb_lock:
        L._thumb_cache.clear()

    for i in range(7):
        p = root / "webscans" / f"img_{i}.jpg"
        p.write_bytes(_make_jpg((600, 450), color=(30 * i % 255, 80, 120)))
        ct, b = L.asset_bytes(str(p), ".jpg", 320, accept_webp=False)
        assert ct == "image/jpeg" and len(b) > 100

    cache_dir = root / ".live_sessions" / ".thumb_cache"
    files = [f for f in cache_dir.iterdir() if f.is_file() and ".tmp." not in f.name]
    assert 1 <= len(files) <= 4, f"disk thumb cache exceeded cap of 4: {len(files)}"

    tall = _make_jpg((400, 2400), color=(100, 150, 200))
    ct, out = L._thumb_from_bytes(tall, "image/jpeg", 360, accept_webp=False)
    assert ct == "image/jpeg"
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (360, 2160)


def test_deleted_scan_leaves_no_thumbs_and_a_cut_cache_file_is_not_served(tmp_path, monkeypatch):
    L = _load_ultra()
    root = tmp_path / "ultra"
    monkeypatch.setattr(L, "HERE", str(root))
    cache_dir = root / ".live_sessions" / ".thumb_cache"
    for scan in ("webscan_aa11", "webscan_bb22"):
        d = root / "webscans" / f"{scan}_images"
        d.mkdir(parents=True)
        (d / "a.jpg").write_bytes(_make_jpg())
        for webp in (False, pil_features.check("webp")):
            L.asset_bytes(str(d / "a.jpg"), ".jpg", 320, accept_webp=webp)
    src = root / "webscans" / "webscan_bb22_images" / "a.jpg"
    good = L.asset_bytes(str(src), ".jpg", 320)
    for f in cache_dir.iterdir():
        f.write_bytes(f.read_bytes()[:-200])
    with L._thumb_lock:
        L._thumb_cache.clear()
    assert L.asset_bytes(str(src), ".jpg", 320) == good

    L._wipe_webscan_scratch("webscans/webscan_aa11")
    left = [f.name for f in cache_dir.iterdir()]
    assert left and all(n.startswith("webscan_bb22-") for n in left), left


def test_asset_route_does_not_serve_the_thumb_cache(tmp_path, monkeypatch):
    import http.client
    from http.server import ThreadingHTTPServer
    L = _load_ultra()
    root = tmp_path / "ultra"
    monkeypatch.setattr(L, "HERE", str(root))
    (root / "webscans").mkdir(parents=True)
    src = root / "webscans" / "a.jpg"
    src.write_bytes(_make_jpg())
    L.asset_bytes(str(src), ".jpg", 320, accept_webp=True)
    name = next((root / ".live_sessions" / ".thumb_cache").iterdir()).name
    srv = ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        def code(p):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            c.request("GET", "/asset?p=" + p)
            return c.getresponse().status
        assert code("webscans/a.jpg") == 200
        assert code(".live_sessions/.thumb_cache/" + name) == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_waiters_outlast_a_slow_image(monkeypatch):
    """Fails if waiters give up before the owner: they answered 404 for an image that then arrived."""
    L = _load_ultra()
    monkeypatch.setattr(L, "_blocked_media_host", lambda host: False)
    seen = []

    class Ev(threading.Event):
        def wait(self, timeout=None):
            seen.append(timeout)
            self.set()
            return True

    url = "https://site01.example/media/nmp-slow.jpg"
    box = [Ev(), ("image/jpeg", b"x")]
    monkeypatch.setitem(L._media_inflight, (url, 360, "jpeg"), box)
    assert L.fetch_remote_thumb(url, 360) == ("image/jpeg", b"x")
    assert seen == [None]
