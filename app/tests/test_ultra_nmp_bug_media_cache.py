"""Guard tests (NMP BUG): fetch_remote_thumb never caches failures or undecoded blobs, caches stay byte-bounded, and _file_sig catches inode swaps."""
import io
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def _make_jpg(color=(180, 90, 60), size=(400, 300)):
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def test_fetch_remote_thumb_does_not_cache_transient_failures_or_corrupt_blobs(monkeypatch):
    """Fails on main: _media_cache permanently stores (None, None) on error and stores corrupt raw bytes on Pillow failure."""
    L = _load_ultra()
    state = {"mode": "err500", "hits": 0}
    good_jpg = _make_jpg((30, 180, 90))

    class FakeResp:
        def __init__(self, data, ctype="image/jpeg"):
            self._data = data
            self.headers = {"Content-Type": ctype}

        def read(self, n=-1):
            return self._data[:n] if n and n > 0 else self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=8):
        state["hits"] += 1
        if state["mode"] == "err500":
            raise urllib.error.HTTPError(req.full_url, 500, "err", {}, None)
        if state["mode"] == "corrupt":
            return FakeResp(b"not-a-valid-image-payload-" * 500, "image/jpeg")
        return FakeResp(good_jpg, "image/jpeg")

    monkeypatch.setattr(L, "_blocked_media_host", lambda host: False)
    monkeypatch.setattr(L, "_open_media", fake_urlopen)
    clock = {"t": 1000.0}
    monkeypatch.setattr(L.time, "monotonic", lambda: clock["t"])
    with L._media_lock:
        L._media_cache.clear()
        L._media_failed.clear()

    url1 = "https://site01.example/media/nmp-bug-transient-500.jpg"
    ct1, b1 = L.fetch_remote_thumb(url1, 360, accept_webp=False)
    assert ct1 is None and b1 is None

    # A temporary failure is not asked again right away...
    assert L.fetch_remote_thumb(url1, 520, accept_webp=False) == (None, None) and state["hits"] == 1
    # ...but once the wait is over and upstream recovered it must succeed instead of serving (None, None) forever
    state["mode"] = "good"
    clock["t"] += L._MEDIA_RETRY_SOON + 1
    ct2, b2 = L.fetch_remote_thumb(url1, 360, accept_webp=False)
    assert ct2 == "image/jpeg" and b2 is not None and len(b2) > 100
    assert state["hits"] == 2

    # Corrupt/undecodable image must not stay cached once upstream is replaced with a real image
    url2 = "https://site01.example/media/nmp-bug-corrupt.jpg"
    state["mode"] = "corrupt"
    raw = L.fetch_remote_thumb(url2, 360, accept_webp=False)
    assert L.fetch_remote_thumb(url2, 360, accept_webp=False) == raw and state["hits"] == 3
    state["mode"] = "good"
    clock["t"] += L._MEDIA_RETRY_LATE + 1
    ct3, b3 = L.fetch_remote_thumb(url2, 360, accept_webp=False)
    assert ct3 == "image/jpeg" and b3 is not None
    with Image.open(io.BytesIO(b3)) as im:
        assert im.size[0] == 360


def test_media_and_thumb_caches_enforce_byte_bound(monkeypatch):
    """Fails on main: _media_cache and _thumb_cache have no byte bound."""
    L = _load_ultra()
    assert hasattr(L, "_MEDIA_CACHE_MAX_BYTES") and L._MEDIA_CACHE_MAX_BYTES <= 32 * 1024 * 1024
    assert hasattr(L, "_THUMB_CACHE_MAX_BYTES") and L._THUMB_CACHE_MAX_BYTES <= 32 * 1024 * 1024

    monkeypatch.setattr(L, "_MEDIA_CACHE_MAX_BYTES", 20_000)
    monkeypatch.setattr(L, "_blocked_media_host", lambda host: False)
    jpg = _make_jpg((120, 40, 200), size=(600, 600))

    class FakeResp:
        headers = {"Content-Type": "image/jpeg"}
        def read(self, n=-1): return jpg
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(L, "_open_media", lambda req, timeout=8: FakeResp())
    with L._media_lock:
        L._media_cache.clear()
        if hasattr(L, "_media_cache_bytes"):
            L._media_cache_bytes = 0

    for i in range(15):
        ct, b = L.fetch_remote_thumb(f"https://site01.example/media/bound-{i}.jpg", 360, accept_webp=False)
        assert ct == "image/jpeg" and b

    with L._media_lock:
        total_b = sum(len(v[1]) for v in L._media_cache.values() if v and v[1])
    assert total_b <= 20_000, f"_media_cache exceeded byte cap: {total_b} > 20000"


def test_asset_bytes_invalidates_on_atomic_replace_with_same_mtime_and_size(tmp_path):
    """Fails on main: _file_sig only checks (mtime_ns, size), missing an atomic replace with identical mtime+size."""
    L = _load_ultra()
    dst = tmp_path / "same_meta.png"
    tmp_new = tmp_path / "same_meta.tmp.png"

    # Two distinct raw uncompressed BMP files of the exact same byte length and identical mtime_ns
    b1_io, b2_io = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (400, 300), (220, 30, 30)).save(b1_io, "BMP")
    Image.new("RGB", (400, 300), (30, 30, 220)).save(b2_io, "BMP")
    raw1, raw2 = b1_io.getvalue(), b2_io.getvalue()
    assert len(raw1) == len(raw2)

    dst.write_bytes(raw1)
    st1 = os.stat(dst)
    ct1, out1 = L.asset_bytes(str(dst), ".bmp", 200, accept_webp=False)
    assert ct1 == "image/jpeg"

    # Atomic replace with a new inode that preserves exact mtime_ns and byte size
    tmp_new.write_bytes(raw2)
    os.utime(tmp_new, ns=(st1.st_atime_ns, st1.st_mtime_ns))
    os.replace(tmp_new, dst)
    st2 = os.stat(dst)
    assert st2.st_mtime_ns == st1.st_mtime_ns and st2.st_size == st1.st_size and st2.st_ino != st1.st_ino

    ct2, out2 = L.asset_bytes(str(dst), ".bmp", 200, accept_webp=False)
    assert ct2 == "image/jpeg"
    assert out1 != out2, "asset_bytes served stale cached thumbnail after atomic inode replacement"


def test_dead_images_are_not_asked_again_on_every_view(monkeypatch):
    """Fails without the retry wait: every view of a report asks the leak site again for each dead image."""
    L = _load_ultra()
    hits, clock = [], {"t": 1000.0}

    class Html:
        headers = {"Content-Type": "text/html"}
        def read(self, n=-1): return b"<html>gone</html>"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=8):
        hits.append(req.full_url)
        if "html" in req.full_url:
            return Html()
        raise urllib.error.HTTPError(req.full_url, int(req.full_url.rsplit("-", 1)[1]), "err", {}, None)

    monkeypatch.setattr(L.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(L, "_blocked_media_host", lambda host: False)
    monkeypatch.setattr(L, "_open_media", fake_urlopen)
    with L._media_lock:
        L._media_cache.clear()
        L._media_failed.clear()
    urls = [f"https://site01.example/media/dead-{x}" for x in ("404", "403", "429", "503", "html")]
    for _ in range(5):
        for u in urls:
            assert L.fetch_remote_thumb(u, 360) == (None, None)
    assert sorted(hits) == sorted(urls)
    clock["t"] += L._MEDIA_RETRY_SOON + 1
    hits.clear()
    for u in urls:
        L.fetch_remote_thumb(u, 360)
    assert sorted(hits) == sorted(u for u in urls if u[-3:] in ("429", "503"))
    for i in range(L._MEDIA_FAILED_CAP + 50):
        L._media_fail_put(f"x{i}", (None, None), 60)
    assert len(L._media_failed) <= L._MEDIA_FAILED_CAP
