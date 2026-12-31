#!/usr/bin/env python3
"""Repeatable end-to-end timing benchmark for ultra/ (NFO).

Runs the REAL ultra/live_stream_site.py server locally on 127.0.0.1 with synthetic
fixtures only (never real creators, never real leak sites, no .env).

Measures median and worst of N runs (default 3) on:
  - desktop (1440x900, unthrottled)
  - phone   (390x844, 4x CPU slowdown + Fast 4G)

Flows:
  (a) Finished /s/<slug> report (cold server per run):
      - demo:  HANDOFF section 7 demo report (65 links, 4 *.example hosts)
      - whale: ~10,000 links over 60 *.example hosts + 40 local gallery images + 36 CSE thumbs
      Metrics: handle_count_ms, count_final_ms, first_image_ms, fully_rendered_ms,
               longest_block_ms, tbt_ms, max_raf_gap_ms, cls, wire_bytes
  (b) Live scan against local stub server with fixture pages (12 *.example hosts):
      Start tapped -> first progress line -> first leak on the wall (+ count > 0).
  (c) Server micro-profile: cold vs warm endpoint latency + internal function timings (>20ms).

Usage (on jaka, inside suite-slot):
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra.py --runs 3
"""
import argparse
import base64
import hashlib
import io
import json
import os
import pathlib
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
ULTRA_SRC = ROOT / "ultra"

FAST4G = {
    "offline": False,
    "latency": 165,
    "downloadThroughput": 9e6 / 8 * 0.9,
    "uploadThroughput": 1.5e6 / 8 * 0.9,
}
VIEWPORTS = (
    ("desktop", {"width": 1440, "height": 900}, False),
    ("phone", {"width": 390, "height": 844}, True),
)

STUB_DELAY_HTML = 0.020
STUB_DELAY_IMG = 0.015


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _summary(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return {"median": None, "worst": None, "runs": []}
    return {
        "median": round(statistics.median(vals), 1),
        "worst": round(max(vals), 1),
        "runs": [round(v, 1) for v in vals],
    }


def _make_synth_jpeg(w, h, seed, quality=82, detailed=True):
    """Deterministic synthetic JPEG (no real creator imagery)."""
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (w, h))
    dr = ImageDraw.Draw(im)
    r0 = (seed * 53 + 40) % 200
    g0 = (seed * 97 + 60) % 200
    b0 = (seed * 131 + 80) % 200
    step = max(4, h // (48 if detailed else 12))
    for y in range(0, h, step):
        t = (y * 17 + seed * 31) % 256 if detailed else (y * 3 + seed * 11) % 90
        dr.rectangle([0, y, w, y + step], fill=((r0 + t) % 255, (g0 + t // 2) % 255, (b0 + t // 3) % 255))
    n_shapes = 18 if detailed else 5
    for k in range(n_shapes):
        x1 = ((seed * 37 + k * 73) % max(1, w - 40))
        y1 = ((seed * 61 + k * 89) % max(1, h - 40))
        sz = 20 + ((seed + k * 19) % max(20, min(w, h) // 5))
        col = ((r0 + k * 29) % 255, (g0 + k * 41) % 255, (b0 + k * 53) % 255)
        dr.ellipse([x1, y1, x1 + sz, y1 + sz], fill=col)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def populate_demo_and_whale(ultra_dir: pathlib.Path, asset_cache_dir: pathlib.Path):
    """Populate ultra_dir with HANDOFF demo report + synthetic 10k-link whale report.
    Reuses generated JPEG bytes from asset_cache_dir across runs so setup is <50ms."""
    (ultra_dir / ".live_sessions").mkdir(parents=True, exist_ok=True)
    (ultra_dir / "webscans").mkdir(parents=True, exist_ok=True)

    # 1. Demo report (exact HANDOFF section 7 recipe)
    shutil.copyfile(ultra_dir / "fixtures" / "demo.crawl.json",
                    ultra_dir / "webscans" / "webscan_demo.crawl.json")
    (ultra_dir / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator",
                    "prefix": "webscans/webscan_demo", "created": 1700000000}),
        encoding="utf-8",
    )

    # 2. Whale report: ~10,000 links over 60 *.example hosts + 40 local gallery images + 36 CSE thumbs
    asset_cache_dir.mkdir(parents=True, exist_ok=True)
    whale_prefix = "webscans/webscan_whale"
    hosts = [f"site{i:02d}.example" for i in range(1, 61)]

    # Heavy-tailed Zipf link counts summing to exactly 10,000 across 60 hosts
    # (~15 big hosts hold most links, tail hosts hold 3-15 links -> matches live ~51 KB /api/state & ~1.4 MB /api/stream)
    weights = [1.0 / (i + 1.0) ** 1.55 for i in range(60)]
    wsum = sum(weights)
    counts = [max(4, int(round(10000 * w / wsum))) for w in weights]
    diff = 10000 - sum(counts)
    counts[0] += diff

    crawl_records = []
    meta_lines = []
    direct_media_lines = []
    for hi, (dom, n) in enumerate(zip(hosts, counts)):
        n_pages = max(4, n // 4)
        n_media = n - n_pages
        pages = [f"https://{dom}/janedoee/post/{p:04d}/" for p in range(n_pages)]
        media = [f"https://{dom}/media/janedoee-{hi:02d}-{m:04d}.jpg" for m in range(n_media)]
        crawl_records.append({"domain": dom, "pages": pages, "media": media})
        for idx_p, u in enumerate(pages):
            bkt = "LIKELY" if (idx_p % 7 != 0) else "POSSIBLE"
            meta_lines.append(json.dumps({"url": u, "domain": dom, "bucket": bkt}))
        for idx_m, u in enumerate(media):
            bkt = "LIKELY" if (idx_m % 10 != 0) else "POSSIBLE"
            meta_lines.append(json.dumps({"url": u, "domain": dom, "bucket": bkt}))
            direct_media_lines.append(u)

    (ultra_dir / "webscans" / "webscan_whale.crawl.json").write_text(
        json.dumps(crawl_records), encoding="utf-8"
    )
    (ultra_dir / "webscans" / "webscan_whale.real_aliases.txt").write_text(
        "janedoee\njanedoe.fit\njdoeex\n", encoding="utf-8"
    )

    exdir = ultra_dir / "exports" / "webscans" / "webscan_whale_latest"
    exdir.mkdir(parents=True, exist_ok=True)
    (exdir / "metadata.jsonl").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
    (exdir / "direct_media_urls.txt").write_text("\n".join(direct_media_lines) + "\n", encoding="utf-8")

    # 40 local gallery images (1200x900 realistic synthetic JPEGs, cached in asset_cache_dir)
    gdir = ultra_dir / "webscans" / "webscan_whale_gallery_imgs"
    gdir.mkdir(parents=True, exist_ok=True)
    gal_map_lines = []
    for i in range(40):
        dom = hosts[i]
        fn = f"{dom.replace('.', '-')}.jpg"
        cached = asset_cache_dir / f"gal_{i:02d}.jpg"
        if not cached.exists():
            cached.write_bytes(_make_synth_jpeg(1200, 900, seed=100 + i, quality=85))
        shutil.copyfile(cached, gdir / fn)
        gal_map_lines.append(f"webscans/webscan_whale_gallery_imgs/{fn}|{dom}")
    (ultra_dir / "webscans" / "webscan_whale_gallery.txt").write_text(
        "\n".join(gal_map_lines) + "\n", encoding="utf-8"
    )

    # 36 base64 CSE thumbnails (~5.5 KB binary / ~7.4 KB base64 each => ~270 KB /api/assets matching live 273 KB)
    img_meta = []
    images = []
    for i in range(36):
        cached = asset_cache_dir / f"cse_v2_{i:02d}.jpg"
        if not cached.exists():
            cached.write_bytes(_make_synth_jpeg(220, 260, seed=300 + i, quality=65, detailed=False))
        b64 = "data:image/jpeg;base64," + base64.b64encode(cached.read_bytes()).decode("ascii")
        dom = hosts[i % 24]
        img_meta.append({"data": b64, "host": dom, "title": f"janedoee leaked gallery #{i + 1} - {dom}"})
        images.append(b64)

    cse_obj = {
        "google_total": "42800",
        "n_sites": 40,
        "n_results": 36,
        "images": images,
        "img_meta": img_meta,
        "sites": [{"domain": hosts[i], "url": f"https://{hosts[i]}/janedoee/", "occ": counts[i]}
                  for i in range(40)],
        "top_leaks": [f"https://{hosts[i]}/janedoee/post/0000/" for i in range(12)],
        "query": '"janedoee" (onlyfans leaks OR nude OR leaks)',
    }
    (ultra_dir / "webscans" / "webscan_whale.cse.json").write_text(
        json.dumps(cse_obj), encoding="utf-8"
    )

    (ultra_dir / ".live_sessions" / "whaleRep0001.json").write_text(
        json.dumps({
            "slug": "whaleRep0001",
            "handle": "janedoee",
            "aliases": ["janedoee", "janedoe.fit", "jdoeex"],
            "prefix": whale_prefix,
            "created": 1700000000,
        }),
        encoding="utf-8",
    )


def copy_ultra_tree(dst: pathlib.Path, ultra_src: pathlib.Path = ULTRA_SRC):
    shutil.copytree(
        ultra_src, dst,
        ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns", "__pycache__"),
    )


# ---------------------------------------------------------------------------
# Local stub server + sitecustomize shim for Flow (b) live scan
# ---------------------------------------------------------------------------
SITECUSTOMIZE_CODE = r'''
import os, socket, sys, urllib.parse, urllib.request

_STUB_PORT = int(os.environ.get("ULTRA_BENCH_STUB_PORT", "0") or 0)

# Hard loopback-only socket guard for every process in the bench tree.
_orig_connect = socket.socket.connect
def _guarded_connect(self, addr):
    if self.family != socket.AF_UNIX:
        host = addr[0] if isinstance(addr, tuple) else str(addr)
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(f"ultra-bench blocked non-loopback: {addr}")
    return _orig_connect(self, addr)
socket.socket.connect = _guarded_connect

if _STUB_PORT:
    _orig_urlopen = urllib.request.urlopen

    def _rewrite_example_url(url_or_req):
        if isinstance(url_or_req, urllib.request.Request):
            u = url_or_req.full_url
            sp = urllib.parse.urlsplit(u)
            if (sp.hostname or "").lower().endswith(".example"):
                new_url = f"http://127.0.0.1:{_STUB_PORT}{sp.path or '/'}" + (f"?{sp.query}" if sp.query else "")
                hdrs = dict(url_or_req.header_items())
                hdrs["X-Bench-Host"] = sp.hostname
                return urllib.request.Request(new_url, data=url_or_req.data, headers=hdrs, method=url_or_req.get_method())
            return url_or_req
        if isinstance(url_or_req, str):
            sp = urllib.parse.urlsplit(url_or_req)
            if (sp.hostname or "").lower().endswith(".example"):
                new_url = f"http://127.0.0.1:{_STUB_PORT}{sp.path or '/'}" + (f"?{sp.query}" if sp.query else "")
                return urllib.request.Request(new_url, headers={"X-Bench-Host": sp.hostname})
        return url_or_req

    def _stub_urlopen(url, *a, **kw):
        kw.pop("context", None) if isinstance(url, (str, urllib.request.Request)) and (
            urllib.parse.urlsplit(url.full_url if hasattr(url, "full_url") else url).hostname or ""
        ).lower().endswith(".example") else None
        return _orig_urlopen(_rewrite_example_url(url), *a, **kw)

    urllib.request.urlopen = _stub_urlopen

    # Import hook to patch fetch_common, title_aliases, and live_stream_site._blocked_media_host
    # ONLY for *.example synthetic stub hosts (real private/loopback blocks stay intact).
    import importlib.abc

    class _BenchHook(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            return None

    _orig_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def _patched_import(name, globals=None, locals=None, fromlist=(), level=0):
        mod = _orig_import(name, globals, locals, fromlist, level)
        if name == "fetch_common" and not getattr(mod, "_bench_patched", False):
            mod._bench_patched = True
            mod._curl = None
            mod.BACKEND = "urllib"
        elif name == "title_aliases" and not getattr(mod, "_bench_patched", False):
            mod._bench_patched = True
            mod._LISTERS = ("https://site01.example/models/{s}/", "https://site02.example/models/{s}/")
            mod._HOP_HOSTS = mod._LISTERS
            mod._HOST_TMPL = mod._LISTERS
        return mod

    if isinstance(__builtins__, dict):
        __builtins__["__import__"] = _patched_import
    else:
        __builtins__.__import__ = _patched_import

    # Patch live_stream_site._blocked_media_host when run as __main__ via sys.setprofile? Simpler:
    # allow *.example in socket.getaddrinfo (returning 93.184.216.34) ONLY so _blocked_media_host
    # passes *.example while 127.0.0.1/localhost/10.x/192.168.x stay blocked, and _stub_urlopen
    # routes *.example to 127.0.0.1:_STUB_PORT!
    _orig_getaddrinfo = socket.getaddrinfo
    def _stub_getaddrinfo(host, port, *a, **kw):
        if isinstance(host, str) and host.lower().endswith(".example"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 80)))]
        return _orig_getaddrinfo(host, port, *a, **kw)
    socket.getaddrinfo = _stub_getaddrinfo
'''


def start_stub_server(asset_cache_dir: pathlib.Path):
    """Start local loopback stub HTTP server serving fixture pages + synthetic images for *.example."""
    asset_cache_dir.mkdir(parents=True, exist_ok=True)
    imgs = []
    for i in range(6):
        p = asset_cache_dir / f"stub_media_{i}.jpg"
        if not p.exists():
            p.write_bytes(_make_synth_jpeg(600, 800, seed=500 + i, quality=80))
        imgs.append(p.read_bytes())

    req_count = {"html": 0, "img": 0, "other": 0}
    lock = threading.Lock()

    class StubHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, ctype, body: bytes):
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            host = (self.headers.get("X-Bench-Host") or "site01.example").lower()
            sp = urllib.parse.urlsplit(self.path)
            path = sp.path

            if path.startswith("/media/") and path.endswith(".jpg"):
                time.sleep(STUB_DELAY_IMG)
                with lock:
                    req_count["img"] += 1
                idx = int(hashlib.md5((host + path).encode()).hexdigest(), 16) % len(imgs)
                return self._send(200, "image/jpeg", imgs[idx])

            time.sleep(STUB_DELAY_HTML)
            segs = [s for s in path.split("/") if s]
            # Reject pagination (?page=2 or /page/2) and out-of-range indices
            if "page=" in sp.query or "page" in segs:
                with lock:
                    req_count["other"] += 1
                return self._send(404, "text/plain", b"not found")

            # Profile root: /models/<handle>/
            if len(segs) == 2 and segs[0] == "models":
                h = segs[1].lower()
                if "janedoee" not in h and "jdoeex" not in h:
                    return self._send(404, "text/plain", b"not found")
                with lock:
                    req_count["html"] += 1
                # Include one co-alias in title on site01 so title_aliases exercises its real parser
                title = ("janedoee / jdoeex Nude Leaks OnlyFans - Site01"
                         if host == "site01.example"
                         else f"{h} Nude Leaks OnlyFans - {host}")
                links = "".join(f'<a href="/models/{h}/{i}/">Post {i}</a>' for i in range(1, 3))
                media = "".join(
                    f'<img src="https://{host}/media/{h}-p0-{k}.jpg">' for k in range(1, 5)
                )
                body = f"<!doctype html><html><head><title>{title}</title></head><body><h1>{h} leaks</h1>{links}{media}</body></html>"
                return self._send(200, "text/html; charset=utf-8", body.encode())

            # Numbered post: /models/<handle>/<idx>/
            if len(segs) == 3 and segs[0] == "models" and segs[2].isdigit():
                h = segs[1].lower()
                idx = int(segs[2])
                if ("janedoee" not in h and "jdoeex" not in h) or idx < 1 or idx > 2:
                    return self._send(404, "text/plain", b"not found")
                with lock:
                    req_count["html"] += 1
                media = "".join(
                    f'<img src="https://{host}/media/{h}-p{idx}-{k}.jpg">' for k in range(1, 4)
                )
                body = f"<!doctype html><html><head><title>{h} post {idx}</title></head><body>{media}</body></html>"
                return self._send(200, "text/html; charset=utf-8", body.encode())

            with lock:
                req_count["other"] += 1
            return self._send(404, "text/plain", b"not found")

    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), StubHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port, req_count


def write_stub_detection_map(ultra_dir: pathlib.Path, n_hosts: int = 12):
    dmap = {}
    for i in range(1, n_hosts + 1):
        dom = f"site{i:02d}.example"
        dmap[dom] = {
            "method": "profile",
            "check_url": f"https://{dom}/models/{{name}}/",
            "content_url": f"https://{dom}/models/{{name}}/{{idx}}/",
            "idx_type": "seq",
            "idx_max": 2,
            "verified": True,
            "leaks_found": 100 - i,
        }
    (ultra_dir / "bruqi_detection_map.json").write_text(json.dumps(dmap, indent=2), encoding="utf-8")


def start_ultra_server(ultra_dir: pathlib.Path, scan_enabled: bool, stub_port: int = 0,
                       shim_dir: pathlib.Path = None):
    port = free_port()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(ultra_dir),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "SCAN_ENABLED": "1" if scan_enabled else "0",
        "INCOGNITON_DISABLE": "1",
    }
    if shim_dir is not None:
        env["PYTHONPATH"] = str(shim_dir)
    if stub_port:
        env["ULTRA_BENCH_STUB_PORT"] = str(stub_port)
    err_path = ultra_dir / "server.err"
    err_fh = open(err_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open", "--port", str(port)],
        cwd=str(ultra_dir),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=err_fh,
        close_fds=True,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(150):
        if proc.poll() is not None:
            err_fh.close()
            raise RuntimeError(f"ultra exited early rc={proc.returncode}:\n{err_path.read_text()}")
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=1) as r:
                if r.status == 200:
                    return proc, err_fh, base
        except OSError:
            time.sleep(0.05)
    stop_proc(proc, err_fh)
    raise RuntimeError(f"ultra did not become healthy:\n{err_path.read_text()}")


def stop_proc(proc, err_fh=None):
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        except Exception:
            pass
    if err_fh is not None:
        try:
            err_fh.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Client-side observer script (LongTasks, CLS, rAF gap, EventSource/fetch timings)
# ---------------------------------------------------------------------------
CLIENT_INIT_JS = r"""
(() => {
  const B = window.__UBENCH = {
    longTasks: [],
    cls: 0,
    clsEntries: [],
    maxRafGap: 0,
    rafLast: performance.now(),
    sseOpenAt: null,
    sseSnapshotAt: null,
    sseFirstBatchAt: null,
    clickAt: null,
  };
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        B.longTasks.push({ start: Math.round(e.startTime), dur: Math.round(e.duration) });
      }
    }).observe({ type: 'longtask', buffered: true });
  } catch (e) {}
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        if (!e.hadRecentInput) {
          B.cls += e.value;
          B.clsEntries.push({ start: Math.round(e.startTime), value: Number(e.value.toFixed(4)) });
        }
      }
    }).observe({ type: 'layout-shift', buffered: true });
  } catch (e) {}
  function rafTick(t) {
    const gap = t - B.rafLast;
    if (gap > B.maxRafGap && B.rafLast > 0) B.maxRafGap = gap;
    B.rafLast = t;
    requestAnimationFrame(rafTick);
  }
  requestAnimationFrame(rafTick);

  const OrigES = window.EventSource;
  if (OrigES) {
    window.EventSource = function(url, cfg) {
      const es = new OrigES(url, cfg);
      if (String(url).indexOf('/api/stream') >= 0) {
        B.sseOpenAt = performance.now();
        es.addEventListener('snapshot', () => { if (B.sseSnapshotAt === null) B.sseSnapshotAt = performance.now(); });
        es.addEventListener('batch', () => { if (B.sseFirstBatchAt === null) B.sseFirstBatchAt = performance.now(); });
      }
      return es;
    };
    window.EventSource.prototype = OrigES.prototype;
  }
})();
"""


def _measure_report_open(browser, ultra_dir: pathlib.Path, shim_dir: pathlib.Path,
                         slug: str, expect: dict, vp_name: str, vp_size: dict, throttle: bool,
                         shot_path: pathlib.Path = None, warm_server: bool = False):
    """Open /s/<slug> in a fresh browser context (cold server, or warm session if warm_server=True)."""
    proc, err_fh, base = start_ultra_server(ultra_dir, scan_enabled=False, shim_dir=shim_dir)
    if warm_server:
        # Warm session in server memory so SSE snapshot carries the full report+by_domain+assets
        try:
            urllib.request.urlopen(f"{base}/api/state?job={slug}", timeout=10).read()
            for _ in range(40):
                st = json.loads(urllib.request.urlopen(f"{base}/api/state?job={slug}", timeout=10).read())
                if (st.get("report") or {}).get("total", 0) >= expect["total"]:
                    break
                time.sleep(0.05)
        except Exception:
            pass
    non_loopback = []
    wire_bytes = {"total": 0, "by_path": {}}
    try:
        ctx = browser.new_context(viewport=vp_size)
        ctx.add_init_script(CLIENT_INIT_JS)
        page = ctx.new_page()

        def _on_req(req):
            u = urllib.parse.urlparse(req.url)
            if u.scheme in ("http", "https") and (u.hostname or "").lower() != "127.0.0.1":
                non_loopback.append(req.url)

        page.on("request", _on_req)
        cdp = ctx.new_cdp_session(page)
        cdp.send("Network.enable")
        req_urls = {}

        def _on_req_will_send(params):
            req_urls[params["requestId"]] = params["request"]["url"]

        def _on_data_recv(params):
            rid = params["requestId"]
            # Use encodedDataLength only: on unthrottled loopback Chrome fires dataReceived with
            # encodedDataLength=0 then reports the full encoded byte count in a later event.
            n = int(params.get("encodedDataLength") or 0)
            if n <= 0:
                return
            u = req_urls.get(rid, "")
            sp = urllib.parse.urlsplit(u)
            if sp.scheme not in ("http", "https"):
                return
            p = sp.path or "/"
            wire_bytes["total"] += n
            wire_bytes["by_path"][p] = wire_bytes["by_path"].get(p, 0) + n

        cdp.on("Network.requestWillBeSent", _on_req_will_send)
        cdp.on("Network.dataReceived", _on_data_recv)

        if throttle:
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
            cdp.send("Network.emulateNetworkConditions", FAST4G)

        page.goto(f"{base}/s/{slug}", wait_until="domcontentloaded", timeout=45000)

        # Observe report milestones directly in the page (post-paint rAF -> setTimeout(0))
        metrics = page.evaluate(
            """(expect) => new Promise((resolve, reject) => {
                const M = {
                    handleCountMs: null,
                    countFinalMs: null,
                    firstImageMs: null,
                    fullyRenderedMs: null,
                };
                let settled = false;
                let timer = null;
                let poll = null;
                let obs = null;
                const done = (err) => {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer);
                    clearInterval(poll);
                    if (obs) obs.disconnect();
                    if (err) reject(err); else resolve(M);
                };
                timer = setTimeout(() => {
                    const st = {
                        phase: document.body.className,
                        chips: (document.getElementById('chips') || {}).textContent || '',
                        hLeaks: (document.getElementById('h_leaks') || {}).textContent || '',
                        bars: document.querySelectorAll('#bars .bar').length,
                        groups: document.querySelectorAll('#groups details.lg').length,
                        shots: document.querySelectorAll('#shotgrid .shot').length,
                        heroImgs: document.querySelectorAll('#herofaces img').length,
                        wallImgs: document.querySelectorAll('#livewall .wtile img').length,
                    };
                    done(new Error('report open timed out (45s): ' + JSON.stringify(st) + ' M=' + JSON.stringify(M)));
                }, 45000);

                const parseNum = (s) => parseInt(String(s || '').replace(/[^0-9]/g, ''), 10) || 0;
                const imgLoaded = (im) => im && im.complete && im.naturalWidth > 0;

                const check = () => {
                    const body = document.body;
                    if (!body) return;
                    const isDone = body.classList.contains('phase-done');
                    const chipsTxt = (document.getElementById('chips')?.textContent || '').toLowerCase();
                    const hNum = parseNum(document.getElementById('h_leaks')?.textContent);
                    const sNum = parseNum(document.getElementById('h_sites')?.textContent);

                    if (M.handleCountMs === null && isDone && chipsTxt.includes(expect.handle) && hNum > 0) {
                        requestAnimationFrame(() => setTimeout(() => {
                            if (M.handleCountMs === null) M.handleCountMs = performance.now();
                        }, 0));
                    }
                    if (M.countFinalMs === null && isDone && chipsTxt.includes(expect.handle) &&
                        hNum === expect.total && sNum === expect.domains) {
                        requestAnimationFrame(() => setTimeout(() => {
                            if (M.countFinalMs === null) M.countFinalMs = performance.now();
                        }, 0));
                    }
                    if (M.firstImageMs === null && expect.hasImages) {
                        const imgs = document.querySelectorAll('#herofaces img, #livewall img, #shotgrid img, #siteshotgrids img');
                        for (const im of imgs) {
                            if (imgLoaded(im)) {
                                const r = im.getBoundingClientRect();
                                if (r.width > 0 && r.height > 0) {
                                    requestAnimationFrame(() => setTimeout(() => {
                                        if (M.firstImageMs === null) M.firstImageMs = performance.now();
                                    }, 0));
                                    break;
                                }
                            }
                        }
                    }

                    // Fully rendered check
                    const barsOk = document.querySelectorAll('#bars .bar').length >= Math.min(22, expect.domains);
                    const groupsOk = document.querySelectorAll('#groups details.lg').length >= expect.domains;
                    const topOk = document.querySelectorAll('#toplist li').length >= Math.min(14, expect.domains);
                    const countOk = isDone && chipsTxt.includes(expect.handle) && hNum === expect.total && sNum === expect.domains;

                    let imgsOk = true;
                    if (expect.gallery > 0) {
                        const shotEls = document.querySelectorAll('#shotgrid .shot');
                        if (shotEls.length < expect.gallery) imgsOk = false;
                        // All in-viewport gallery images must be loaded
                        if (imgsOk) {
                            for (const im of document.querySelectorAll('#shotgrid .shot img')) {
                                const r = im.getBoundingClientRect();
                                if (r.width > 0 && r.top < window.innerHeight + 100 && !imgLoaded(im)) {
                                    imgsOk = false; break;
                                }
                            }
                        }
                    }
                    if (expect.gimages > 0 && imgsOk) {
                        const hImgs = document.querySelectorAll('#herofaces img');
                        if (hImgs.length < Math.min(8, expect.gimages)) imgsOk = false;
                        for (const im of hImgs) if (!imgLoaded(im)) { imgsOk = false; break; }
                        const wImgs = document.querySelectorAll('#livewall .wtile img');
                        if (wImgs.length < Math.min(20, expect.gimages)) imgsOk = false;
                        for (const im of wImgs) if (!imgLoaded(im)) { imgsOk = false; break; }
                    }
                    if (expect.cseSites > 0 && imgsOk) {
                        if (document.querySelectorAll('#gsites .grow').length < expect.cseSites) imgsOk = false;
                        if (document.querySelectorAll('#gstrip .gspanel').length < 1) imgsOk = false;
                    }

                    if (M.fullyRenderedMs === null && countOk && barsOk && groupsOk && topOk && imgsOk) {
                        requestAnimationFrame(() => setTimeout(() => {
                            const now = performance.now();
                            if (M.handleCountMs === null) M.handleCountMs = now;
                            if (M.countFinalMs === null) M.countFinalMs = now;
                            if (M.firstImageMs === null && expect.hasImages) M.firstImageMs = now;
                            M.fullyRenderedMs = now;
                            done(null);
                        }, 0));
                    }
                };
                obs = new MutationObserver(check);
                obs.observe(document.documentElement, { childList: true, subtree: true, attributes: true });
                poll = setInterval(check, 50);
                check();
            })""",
            expect,
        )

        # Wait 2.0s post-render settle window to catch late LongTasks (e.g., buildCard popup at 1500ms) & late CLS
        page.wait_for_timeout(2000)

        if shot_path is not None:
            shot_path.parent.mkdir(parents=True, exist_ok=True)
            # Dismiss cardpop for clean page screenshot if open, OR save both? Save settled state as user sees it,
            # plus dismiss cardpop if open so full report layout is also visible.
            page.screenshot(path=str(shot_path))
            if page.locator("#cardpop.show").count() > 0:
                page.click("#cardclose")
                page.wait_for_timeout(150)
                page.screenshot(path=str(shot_path.with_name(shot_path.stem + "-report.png")))

        diag = page.evaluate("""() => {
            const B = window.__UBENCH;
            const durs = B.longTasks.map(x => x.dur);
            const longest = durs.length ? Math.max(...durs) : 0;
            const tbt = durs.reduce((a, d) => a + Math.max(0, d - 50), 0);
            const over100 = durs.filter(d => d > 100).length;
            const domNodes = document.getElementsByTagName('*').length;
            const cardPopShown = document.getElementById('cardpop')?.classList.contains('show') || false;
            return {
                longest_block_ms: longest,
                tbt_ms: tbt,
                longtask_count: durs.length,
                over100_count: over100,
                long_tasks: B.longTasks.slice(0, 20),
                max_raf_gap_ms: Math.round(B.maxRafGap),
                cls: Number(B.cls.toFixed(4)),
                cls_entries: B.clsEntries.slice(0, 15),
                sse_open_ms: B.sseOpenAt ? Math.round(B.sseOpenAt) : null,
                sse_snapshot_ms: B.sseSnapshotAt ? Math.round(B.sseSnapshotAt) : null,
                sse_first_batch_ms: B.sseFirstBatchAt ? Math.round(B.sseFirstBatchAt) : null,
                dom_nodes: domNodes,
                card_pop_shown: cardPopShown,
            };
        }""")

        ctx.close()
        if non_loopback:
            raise RuntimeError(f"bench attempted non-loopback requests: {non_loopback[:5]}")

        return {
            "handle_count_ms": round(metrics["handleCountMs"], 1) if metrics["handleCountMs"] is not None else None,
            "count_final_ms": round(metrics["countFinalMs"], 1) if metrics["countFinalMs"] is not None else None,
            "first_image_ms": round(metrics["firstImageMs"], 1) if metrics["firstImageMs"] is not None else None,
            "fully_rendered_ms": round(metrics["fullyRenderedMs"], 1) if metrics["fullyRenderedMs"] is not None else None,
            "longest_block_ms": diag["longest_block_ms"],
            "tbt_ms": diag["tbt_ms"],
            "longtask_count": diag["longtask_count"],
            "over100_count": diag["over100_count"],
            "max_raf_gap_ms": diag["max_raf_gap_ms"],
            "cls": diag["cls"],
            "dom_nodes": diag["dom_nodes"],
            "sse_open_ms": diag["sse_open_ms"],
            "sse_snapshot_ms": diag["sse_snapshot_ms"],
            "sse_first_batch_ms": diag["sse_first_batch_ms"],
            "wire_bytes_total": wire_bytes["total"],
            "wire_by_path": wire_bytes["by_path"],
            "long_tasks_sample": diag["long_tasks"],
            "cls_entries_sample": diag["cls_entries"],
        }
    finally:
        stop_proc(proc, err_fh)


def _measure_live_scan(browser, asset_cache_dir: pathlib.Path, shim_dir: pathlib.Path,
                       stub_port: int, vp_name: str, vp_size: dict, throttle: bool,
                       wait_complete: bool = False, shot_dir: pathlib.Path = None,
                       ultra_src: pathlib.Path = ULTRA_SRC):
    """Flow (b): Start tapped -> first progress line -> first leak on the wall, against local stub."""
    tmp = tempfile.TemporaryDirectory(prefix="ultra-live-")
    ultra_dir = pathlib.Path(tmp.name) / "ultra"
    copy_ultra_tree(ultra_dir, ultra_src=ultra_src)
    write_stub_detection_map(ultra_dir, n_hosts=12)
    proc, err_fh, base = start_ultra_server(ultra_dir, scan_enabled=True, stub_port=stub_port, shim_dir=shim_dir)
    non_loopback = []
    golden_out = None
    try:
        ctx = browser.new_context(viewport=vp_size)
        ctx.add_init_script(CLIENT_INIT_JS)
        page = ctx.new_page()

        def _on_req(req):
            u = urllib.parse.urlparse(req.url)
            if u.scheme in ("http", "https") and (u.hostname or "").lower() != "127.0.0.1":
                non_loopback.append(req.url)

        page.on("request", _on_req)
        cdp = ctx.new_cdp_session(page)
        if throttle:
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
            cdp.send("Network.enable")
            cdp.send("Network.emulateNetworkConditions", FAST4G)

        page.goto(f"{base}/", wait_until="load", timeout=30000)
        page.wait_for_selector("#scanhandle:visible", timeout=15000)
        page.fill("#scanhandle", "janedoee")

        if shot_dir is not None:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"live-{vp_name}-trigger.png"))

        page.evaluate("""() => {
            window.__LIVE_DONE = new Promise((resolve, reject) => {
                const M = { clickAt: null, firstProgressMs: null, firstCountMs: null, firstLeakWallMs: null };
                let settled = false, timer = null, poll = null, obs = null;
                const finish = (err) => {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer); clearInterval(poll);
                    if (obs) obs.disconnect();
                    if (err) reject(err); else resolve(M);
                };
                timer = setTimeout(() => finish(new Error('live scan bench timed out (45s) M=' + JSON.stringify(M))), 45000);
                const parseNum = (s) => parseInt(String(s || '').replace(/[^0-9]/g, ''), 10) || 0;
                const check = () => {
                    if (M.clickAt === null) return;
                    const logTxt = (document.getElementById('scanlog')?.textContent || '').trim();
                    if (M.firstProgressMs === null && logTxt.length > 0) {
                        requestAnimationFrame(() => setTimeout(() => {
                            if (M.firstProgressMs === null) M.firstProgressMs = performance.now() - M.clickAt;
                        }, 0));
                    }
                    const hNum = parseNum(document.getElementById('h_leaks')?.textContent);
                    if (M.firstCountMs === null && hNum > 0) {
                        requestAnimationFrame(() => setTimeout(() => {
                            if (M.firstCountMs === null) M.firstCountMs = performance.now() - M.clickAt;
                        }, 0));
                    }
                    if (M.firstLeakWallMs === null) {
                        const imgs = document.querySelectorAll('#livewall .wtile img');
                        for (const im of imgs) {
                            if (im.complete && im.naturalWidth > 0) {
                                requestAnimationFrame(() => setTimeout(() => {
                                    if (M.firstLeakWallMs === null) M.firstLeakWallMs = performance.now() - M.clickAt;
                                }, 0));
                                break;
                            }
                        }
                    }
                    if (M.firstProgressMs !== null && M.firstLeakWallMs !== null && M.firstCountMs !== null) {
                        finish(null);
                    }
                };
                document.getElementById('scango').addEventListener('click', () => {
                    M.clickAt = performance.now();
                }, { capture: true, once: true });
                obs = new MutationObserver(check);
                obs.observe(document.documentElement, { childList: true, subtree: true, attributes: true });
                poll = setInterval(check, 50);
            });
        }""")

        page.click("#scango")
        m = page.evaluate("() => window.__LIVE_DONE")

        # Grab current job slug from URL
        slug = page.evaluate("() => (location.pathname.match(/^\\/s\\/([A-Za-z0-9_-]+)/) || [])[1] || ''")

        if wait_complete:
            # Wait for scan to finish completely so we can verify deterministic outputs
            page.wait_for_function("() => document.body.classList.contains('scandone')", timeout=60000)
            page.wait_for_timeout(500)
            st = json.loads(urllib.request.urlopen(f"{base}/api/state?job={slug}", timeout=10).read())
            links_txt = urllib.request.urlopen(f"{base}/api/links?job={slug}", timeout=10).read().decode("utf-8")
            links = sorted(ln.strip() for ln in links_txt.splitlines() if ln.strip() and not ln.startswith("#"))
            golden_out = {
                "total": st["report"]["total"],
                "likely": st["report"]["likely"],
                "possible": st["report"]["possible"],
                "direct_media": st["report"]["direct_media"],
                "domains": sorted((d["domain"], d["n"]) for d in st["report"]["domains"]),
                "links_count": len(links),
                "links": links,
            }

        if shot_dir is not None:
            page.screenshot(path=str(shot_dir / f"live-{vp_name}-settled.png"))

        diag = page.evaluate("""() => {
            const B = window.__UBENCH;
            const durs = B.longTasks.map(x => x.dur);
            return {
                longest_block_ms: durs.length ? Math.max(...durs) : 0,
                cls: Number(B.cls.toFixed(4)),
            };
        }""")

        # Cancel scan cleanly before stopping server so child pipeline groups exit immediately
        if slug and not wait_complete:
            try:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/scan/cancel?job={slug}", data=b"", method="POST"),
                    timeout=5,
                ).read()
            except Exception:
                pass
        ctx.close()
        if non_loopback:
            raise RuntimeError(f"live bench attempted non-loopback requests: {non_loopback[:5]}")
        return {
            "first_progress_ms": round(m["firstProgressMs"], 1),
            "first_count_ms": round(m["firstCountMs"], 1),
            "first_leak_wall_ms": round(m["firstLeakWallMs"], 1),
            "longest_block_ms": diag["longest_block_ms"],
            "cls": diag["cls"],
        }, golden_out
    finally:
        stop_proc(proc, err_fh)
        tmp.cleanup()


def run_server_profile(ultra_dir: pathlib.Path, shim_dir: pathlib.Path):
    """Profile raw server endpoints + internal Python functions on the whale report (cold & warm)."""
    out = {}

    # 1) Direct Python micro-profile of report-building & thumbnailing functions
    code = r"""
import json, os, sys, time
sys.path.insert(0, os.getcwd())
import live_stream_site as L

def ms(fn):
    t0 = time.perf_counter()
    res = fn()
    return round((time.perf_counter() - t0) * 1000.0, 2), res

pfx = "webscans/webscan_whale"
adir = L._assets_dir_for(pfx)
t_load_cold, recs = ms(lambda: L.load_crawl(os.path.join(L.HERE, pfx + ".crawl.json")))
t_load_warm, _ = ms(lambda: L.load_crawl(os.path.join(L.HERE, pfx + ".crawl.json")))
t_cse, _ = ms(lambda: L._cse_json(pfx))
t_cat, cat = ms(lambda: L.build_catalog(adir, pfx))
t_rep_meta, rep = ms(lambda: L.build_report(adir, pfx))
t_rep_crawl, _ = ms(lambda: L._report_from_crawl(os.path.join(L.HERE, pfx + ".crawl.json"), aliases=["janedoee", "janedoe.fit", "jdoeex"]))
t_links, lks = ms(lambda: L.full_links(pfx))
t_json_full, _ = ms(lambda: json.dumps(rep).encode("utf-8"))

# Cold Pillow thumbnailing of 1 image and all 40 gallery images at w=520
gal = cat["gallery"]
t_thumb1, (ct, b1) = ms(lambda: L.asset_bytes(os.path.join(L.HERE, gal[0]["src"]), ".jpg", 520))
t_thumb1_warm, _ = ms(lambda: L.asset_bytes(os.path.join(L.HERE, gal[0]["src"]), ".jpg", 520))
t_thumb40, _ = ms(lambda: [L.asset_bytes(os.path.join(L.HERE, g["src"]), ".jpg", 520) for g in gal])
t_thumb40_w360, _ = ms(lambda: [L.asset_bytes(os.path.join(L.HERE, g["src"]), ".jpg", 360) for g in gal])

print(json.dumps({
    "load_crawl_cold_ms": t_load_cold,
    "load_crawl_warm_ms": t_load_warm,
    "cse_json_ms": t_cse,
    "build_catalog_ms": t_cat,
    "build_report_meta_ms": t_rep_meta,
    "report_from_crawl_ms": t_rep_crawl,
    "full_links_ms": t_links,
    "full_links_count": len(lks),
    "json_dumps_report_ms": t_json_full,
    "asset_thumb_1_cold_ms": t_thumb1,
    "asset_thumb_1_warm_ms": t_thumb1_warm,
    "asset_thumb_1_bytes": len(b1),
    "asset_thumb_40_w520_cold_ms": t_thumb40,
    "asset_thumb_40_w360_cold_ms": t_thumb40_w360,
}))
"""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(ultra_dir), "PYTHONPATH": str(shim_dir)}
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ultra_dir), env=env,
                       capture_output=True, text=True, timeout=60, close_fds=True)
    if r.returncode != 0:
        raise RuntimeError(f"server micro-profile failed:\n{r.stderr}")
    out["functions"] = json.loads(r.stdout.strip())

    # 2) HTTP wire sizes & latencies (cold server)
    proc, err_fh, base = start_ultra_server(ultra_dir, scan_enabled=False, shim_dir=shim_dir)
    try:
        def timed_get(path, accept_gzip=True):
            req = urllib.request.Request(base + path)
            if accept_gzip:
                req.add_header("Accept-Encoding", "gzip")
            t0 = time.perf_counter()
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                dt = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "ms": dt,
                    "wire_bytes": len(raw),
                    "encoding": resp.headers.get("Content-Encoding") or "identity",
                    "cache_control": resp.headers.get("Cache-Control") or "",
                }

        ep = {}
        ep["page_html"] = timed_get("/s/whaleRep0001")
        ep["api_state_cold"] = timed_get("/api/state?job=whaleRep0001")
        # Wait briefly for producer_session to populate if cold snapshot was empty
        time.sleep(0.5)
        ep["api_state_warm"] = timed_get("/api/state?job=whaleRep0001")
        ep["api_assets"] = timed_get("/api/assets?job=whaleRep0001")
        ep["asset_w520_cold"] = timed_get("/asset?p=webscans/webscan_whale_gallery_imgs/site01-example.jpg&w=520")
        ep["asset_w520_warm"] = timed_get("/asset?p=webscans/webscan_whale_gallery_imgs/site01-example.jpg&w=520")

        # Measure first 5 s of /api/stream wire bytes using raw socket + select (no SocketIO timeout state)
        import select
        sp_base = urllib.parse.urlsplit(base)
        s = socket.create_connection((sp_base.hostname, sp_base.port), timeout=5)
        try:
            req_raw = (
                f"GET /api/stream?job=whaleRep0001 HTTP/1.1\r\n"
                f"Host: {sp_base.netloc}\r\n"
                f"Accept-Encoding: gzip\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            t0 = time.perf_counter()
            s.sendall(req_raw)
            buf = b""
            hdr_done = False
            enc = "identity"
            stream_bytes = 0
            first_event_ms = None
            events_seen = 0
            while True:
                rem = 5.0 - (time.perf_counter() - t0)
                if rem <= 0:
                    break
                rdy, _, _ = select.select([s], [], [], min(0.25, rem))
                if not rdy:
                    continue
                chunk = s.recv(65536)
                if not chunk:
                    break
                if not hdr_done:
                    buf += chunk
                    if b"\r\n\r\n" in buf:
                        hdr_raw, rest = buf.split(b"\r\n\r\n", 1)
                        hdr_done = True
                        for ln in hdr_raw.decode("latin1").split("\r\n"):
                            if ln.lower().startswith("content-encoding:"):
                                enc = ln.split(":", 1)[1].strip()
                        chunk = rest
                    else:
                        continue
                if chunk:
                    if first_event_ms is None:
                        first_event_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    stream_bytes += len(chunk)
                    events_seen += chunk.count(b"event:")
        finally:
            s.close()
        ep["api_stream_5s"] = {
            "first_event_ms": first_event_ms,
            "wire_bytes_5s": stream_bytes,
            "events_5s": events_seen,
            "encoding": enc,
        }
        out["endpoints"] = ep
    finally:
        stop_proc(proc, err_fh)
    return out


def run_benchmark(args):
    from playwright.sync_api import sync_playwright

    prev_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    t_start = time.perf_counter()
    tmp = tempfile.TemporaryDirectory(prefix="ultra-bench-")
    tmp_path = pathlib.Path(tmp.name)
    asset_cache = tmp_path / "asset_cache"
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    (shim_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_CODE, encoding="utf-8")

    ultra_src = pathlib.Path(args.ultra_dir).resolve() if args.ultra_dir else ULTRA_SRC
    ultra_rep_dir = tmp_path / "ultra_report"
    copy_ultra_tree(ultra_rep_dir, ultra_src=ultra_src)
    populate_demo_and_whale(ultra_rep_dir, asset_cache)

    results = {"runs": args.runs, "mode": args.mode}
    stub_srv = None
    golden_captured = None

    try:
        if args.mode in ("all", "server"):
            results["server_profile"] = run_server_profile(ultra_rep_dir, shim_dir)

        if args.mode in ("all", "report", "live"):
            if args.mode in ("all", "live"):
                stub_srv, stub_port, stub_counts = start_stub_server(asset_cache)
            else:
                stub_port = 0

            launch_args = ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"]
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch(headless=True, args=launch_args)
                except Exception:
                    browser = pw.chromium.launch(headless=True, channel="chrome", args=launch_args)

                if args.mode in ("all", "report"):
                    results["reports"] = {}
                    report_specs = [
                        ("demo", "demoReport01", False, {
                            "handle": "democreator", "total": 65, "domains": 4,
                            "gallery": 0, "gimages": 0, "cseSites": 0, "hasImages": False,
                        }),
                        ("whale", "whaleRep0001", False, {
                            "handle": "janedoee", "total": 10000, "domains": 60,
                            "gallery": 40, "gimages": 36, "cseSites": 40, "hasImages": True,
                        }),
                        ("whale_warm", "whaleRep0001", True, {
                            "handle": "janedoee", "total": 10000, "domains": 60,
                            "gallery": 40, "gimages": 36, "cseSites": 40, "hasImages": True,
                        }),
                    ]
                    if args.only_report:
                        report_specs = [r for r in report_specs if r[0] == args.only_report]

                    for rname, slug, is_warm, expect in report_specs:
                        results["reports"][rname] = {}
                        for vp_name, vp_size, throttle in VIEWPORTS:
                            rows = []
                            for ri in range(args.runs):
                                shot = (pathlib.Path(args.out) / f"{rname}-{vp_name}.png") if (args.out and ri == 0) else None
                                rows.append(_measure_report_open(
                                    browser, ultra_rep_dir, shim_dir, slug, expect,
                                    vp_name, vp_size, throttle, shot_path=shot, warm_server=is_warm,
                                ))
                            keys = [
                                "handle_count_ms", "count_final_ms", "first_image_ms",
                                "fully_rendered_ms", "longest_block_ms", "tbt_ms",
                                "max_raf_gap_ms", "cls", "wire_bytes_total", "dom_nodes",
                                "sse_open_ms", "sse_snapshot_ms", "sse_first_batch_ms",
                            ]
                            agg = {k: _summary([r[k] for r in rows]) for k in keys}
                            agg["over100_runs"] = [r["over100_count"] for r in rows]
                            agg["wire_by_path_run0"] = rows[0]["wire_by_path"]
                            agg["long_tasks_run0"] = rows[0]["long_tasks_sample"]
                            agg["cls_entries_run0"] = rows[0]["cls_entries_sample"]
                            results["reports"][rname][vp_name] = agg

                if args.mode in ("all", "live"):
                    results["live_scan"] = {}
                    for vp_name, vp_size, throttle in VIEWPORTS:
                        rows = []
                        for ri in range(args.runs):
                            want_complete = (vp_name == "desktop" and ri == 0 and bool(args.save_golden or args.check_golden))
                            shot_d = pathlib.Path(args.out) if (args.out and ri == 0) else None
                            row, g_out = _measure_live_scan(
                                browser, asset_cache, shim_dir, stub_port,
                                vp_name, vp_size, throttle,
                                wait_complete=want_complete, shot_dir=shot_d,
                                ultra_src=ultra_src,
                            )
                            rows.append(row)
                            if g_out is not None:
                                golden_captured = g_out
                        keys = ["first_progress_ms", "first_count_ms", "first_leak_wall_ms",
                                "longest_block_ms", "cls"]
                        results["live_scan"][vp_name] = {k: _summary([r[k] for r in rows]) for k in keys}

                browser.close()
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        if stub_srv is not None:
            stub_srv.shutdown()
            stub_srv.server_close()
        tmp.cleanup()

    results["elapsed_s"] = round(time.perf_counter() - t_start, 1)

    if args.save_golden and golden_captured is not None:
        gp = pathlib.Path(args.save_golden)
        gp.parent.mkdir(parents=True, exist_ok=True)
        gp.write_text(json.dumps(golden_captured, indent=2, sort_keys=True), encoding="utf-8")
    if args.check_golden and golden_captured is not None:
        gold = json.loads(pathlib.Path(args.check_golden).read_text(encoding="utf-8"))
        if golden_captured != gold:
            print("GOLDEN MISMATCH: scan output changed!", file=sys.stderr)
            print("Expected:", gold["total"], gold["domains"][:5], file=sys.stderr)
            print("Got:", golden_captured["total"], golden_captured["domains"][:5], file=sys.stderr)
            sys.exit(2)
        print(f"GOLDEN OK: {golden_captured['total']} links across {len(golden_captured['domains'])} sites match exactly.")

    if args.json:
        jp = pathlib.Path(args.json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(results, indent=2), encoding="utf-8")

    print_report(results)
    return results


def print_report(res):
    print(f"\n=== Ultra Benchmark ({res['runs']} runs, mode={res['mode']}, elapsed {res['elapsed_s']}s) ===")
    if "server_profile" in res:
        sp = res["server_profile"]
        print("\n--- SERVER MICRO-PROFILE (whale: 10k links / 60 hosts / 40 local imgs / 36 CSE thumbs) ---")
        fn = sp["functions"]
        for k, v in fn.items():
            flag = "  <-- >20ms" if (k.endswith("_ms") and isinstance(v, (int, float)) and v > 20) else ""
            print(f"  {k:32s}: {v}{flag}")
        print("  Endpoints (cold server):")
        for k, v in sp["endpoints"].items():
            print(f"    {k:20s}: {v}")

    if "reports" in res:
        for rname, vps in res["reports"].items():
            print(f"\n--- REPORT OPEN: {rname.upper()} (median / worst) ---")
            for vp, d in vps.items():
                def fmt_m(k):
                    m = d[k]
                    return f"{m['median']} / {m['worst']}" if m["median"] is not None else "n/a"
                print(f"  [{vp}]")
                print(f"    handle+count visible (ms): {fmt_m('handle_count_ms')}")
                print(f"    count final          (ms): {fmt_m('count_final_ms')}")
                print(f"    first image          (ms): {fmt_m('first_image_ms')}")
                print(f"    fully rendered       (ms): {fmt_m('fully_rendered_ms')}")
                print(f"    longest block        (ms): {fmt_m('longest_block_ms')}  (TBT: {fmt_m('tbt_ms')}, >100ms runs: {d['over100_runs']}, max rAF gap: {fmt_m('max_raf_gap_ms')})")
                print(f"    layout shift (CLS)       : {fmt_m('cls')}")
                print(f"    wire bytes total         : {fmt_m('wire_bytes_total')}  (DOM nodes: {d['dom_nodes']['median']})")
                print(f"    SSE open/snap/batch  (ms): {d['sse_open_ms']['median']} / {d['sse_snapshot_ms']['median']} / {d['sse_first_batch_ms']['median']}")
                print(f"    wire by path (run0)      : {d['wire_by_path_run0']}")
                if d["long_tasks_run0"]:
                    print(f"    long tasks (run0)        : {d['long_tasks_run0'][:8]}")
                if d["cls_entries_run0"]:
                    print(f"    CLS shifts (run0)        : {d['cls_entries_run0'][:8]}")

    if "live_scan" in res:
        print("\n--- LIVE SCAN vs STUB (median / worst) ---")
        for vp, d in res["live_scan"].items():
            def fmt_l(k):
                m = d[k]
                return f"{m['median']} / {m['worst']}" if m["median"] is not None else "n/a"
            print(f"  [{vp}]")
            print(f"    Start -> first progress (ms): {fmt_l('first_progress_ms')}")
            print(f"    Start -> first count>0  (ms): {fmt_l('first_count_ms')}")
            print(f"    Start -> first leak wall(ms): {fmt_l('first_leak_wall_ms')}")
            print(f"    longest block / CLS         : {fmt_l('longest_block_ms')} / {fmt_l('cls')}")


def _run_interleaved(args):
    """Run interleaved (base, pr, pr, base) cycles using the same browser & fixture cache."""
    from playwright.sync_api import sync_playwright

    prev_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    t_start = time.perf_counter()
    tmp = tempfile.TemporaryDirectory(prefix="ultra-ab-")
    tmp_path = pathlib.Path(tmp.name)
    asset_cache = tmp_path / "asset_cache"
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    (shim_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_CODE, encoding="utf-8")

    base_src = pathlib.Path(args.compare_ultra).resolve()
    pr_src = pathlib.Path(args.ultra_dir).resolve() if args.ultra_dir else ULTRA_SRC

    dirs = {}
    for label, src in (("base", base_src), ("pr", pr_src)):
        d = tmp_path / f"ultra_{label}"
        copy_ultra_tree(d, ultra_src=src)
        populate_demo_and_whale(d, asset_cache)
        dirs[label] = d

    # ABBA order per pair (e.g. runs=4 => base, pr, pr, base)
    n_pairs = max(1, (args.runs + 1) // 2)
    order = []
    for _ in range(n_pairs):
        order.extend(["base", "pr", "pr", "base"])

    out = {"order": order, "runs_per_side": len(order) // 2, "mode": args.mode, "base": {}, "pr": {}}
    stub_srv = None
    try:
        if args.mode in ("all", "server"):
            out["base"]["server_profile"] = run_server_profile(dirs["base"], shim_dir)
            out["pr"]["server_profile"] = run_server_profile(dirs["pr"], shim_dir)

        if args.mode in ("all", "report", "live"):
            if args.mode in ("all", "live"):
                stub_srv, stub_port, _ = start_stub_server(asset_cache)
            else:
                stub_port = 0

            launch_args = ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"]
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch(headless=True, args=launch_args)
                except Exception:
                    browser = pw.chromium.launch(headless=True, channel="chrome", args=launch_args)

                if args.mode in ("all", "report"):
                    report_specs = [
                        ("demo", "demoReport01", False, {
                            "handle": "democreator", "total": 65, "domains": 4,
                            "gallery": 0, "gimages": 0, "cseSites": 0, "hasImages": False,
                        }),
                        ("whale", "whaleRep0001", False, {
                            "handle": "janedoee", "total": 10000, "domains": 60,
                            "gallery": 40, "gimages": 36, "cseSites": 40, "hasImages": True,
                        }),
                        ("whale_warm", "whaleRep0001", True, {
                            "handle": "janedoee", "total": 10000, "domains": 60,
                            "gallery": 40, "gimages": 36, "cseSites": 40, "hasImages": True,
                        }),
                    ]
                    if args.only_report:
                        report_specs = [r for r in report_specs if r[0] == args.only_report]
                    for side in ("base", "pr"):
                        out[side]["reports"] = {}
                    for rname, slug, is_warm, expect in report_specs:
                        for side in ("base", "pr"):
                            out[side]["reports"][rname] = {}
                        for vp_name, vp_size, throttle in VIEWPORTS:
                            bucket = {"base": [], "pr": []}
                            seen_shot = set()
                            for side in order:
                                shot = None
                                if args.out and side not in seen_shot:
                                    seen_shot.add(side)
                                    shot = pathlib.Path(args.out) / f"{side}-{rname}-{vp_name}.png"
                                bucket[side].append(_measure_report_open(
                                    browser, dirs[side], shim_dir, slug, expect,
                                    vp_name, vp_size, throttle, shot_path=shot, warm_server=is_warm,
                                ))
                            keys = [
                                "handle_count_ms", "count_final_ms", "first_image_ms",
                                "fully_rendered_ms", "longest_block_ms", "tbt_ms",
                                "max_raf_gap_ms", "cls", "wire_bytes_total", "dom_nodes",
                                "sse_open_ms", "sse_snapshot_ms", "sse_first_batch_ms",
                            ]
                            for side in ("base", "pr"):
                                rows = bucket[side]
                                agg = {k: _summary([r[k] for r in rows]) for k in keys}
                                agg["over100_runs"] = [r["over100_count"] for r in rows]
                                agg["wire_by_path_run0"] = rows[0]["wire_by_path"]
                                agg["long_tasks_run0"] = rows[0]["long_tasks_sample"]
                                agg["cls_entries_run0"] = rows[0]["cls_entries_sample"]
                                out[side]["reports"][rname][vp_name] = agg

                if args.mode in ("all", "live"):
                    for side in ("base", "pr"):
                        out[side]["live_scan"] = {}
                    srcs = {"base": base_src, "pr": pr_src}
                    goldens = {}
                    for vp_name, vp_size, throttle in VIEWPORTS:
                        bucket = {"base": [], "pr": []}
                        seen_shot = set()
                        for side in order:
                            want_complete = (vp_name == "desktop" and side not in goldens)
                            shot_d = None
                            if args.out and side not in seen_shot:
                                seen_shot.add(side)
                                shot_d = pathlib.Path(args.out) / side
                            row, g_out = _measure_live_scan(
                                browser, asset_cache, shim_dir, stub_port,
                                vp_name, vp_size, throttle,
                                wait_complete=want_complete, shot_dir=shot_d,
                                ultra_src=srcs[side],
                            )
                            bucket[side].append(row)
                            if g_out is not None:
                                goldens[side] = g_out
                        keys = ["first_progress_ms", "first_count_ms", "first_leak_wall_ms",
                                "longest_block_ms", "cls"]
                        for side in ("base", "pr"):
                            out[side]["live_scan"][vp_name] = {k: _summary([r[k] for r in bucket[side]]) for k in keys}
                    if "base" in goldens and "pr" in goldens:
                        out["golden_match"] = (goldens["base"] == goldens["pr"])
                        if not out["golden_match"]:
                            print("GOLDEN MISMATCH between base and pr live scan!", file=sys.stderr)
                            sys.exit(2)
                browser.close()
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        if stub_srv is not None:
            stub_srv.shutdown()
            stub_srv.server_close()
        tmp.cleanup()

    out["elapsed_s"] = round(time.perf_counter() - t_start, 1)
    if args.json:
        jp = pathlib.Path(args.json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(out, indent=2), encoding="utf-8")

    print(f"\n=== INTERLEAVED A/B ({out['order']}, elapsed {out['elapsed_s']}s) ===")
    if "server_profile" in out["base"]:
        print("\n--- SERVER MICRO-PROFILE (base -> pr) ---")
        bf, pf = out["base"]["server_profile"]["functions"], out["pr"]["server_profile"]["functions"]
        for k in bf:
            print(f"  {k:32s}: {bf[k]} -> {pf.get(k)}")
        be, pe = out["base"]["server_profile"]["endpoints"], out["pr"]["server_profile"]["endpoints"]
        for k in be:
            print(f"  EP {k:20s}: {be[k]} -> {pe.get(k)}")
    if "reports" in out["base"]:
        for rname in out["base"]["reports"]:
            print(f"\n--- REPORT {rname.upper()} (median / worst: base -> pr) ---")
            for vp in out["base"]["reports"][rname]:
                bd, pd = out["base"]["reports"][rname][vp], out["pr"]["reports"][rname][vp]
                print(f"  [{vp}]")
                for k in ("handle_count_ms", "count_final_ms", "first_image_ms", "fully_rendered_ms",
                          "longest_block_ms", "tbt_ms", "cls", "wire_bytes_total"):
                    bm, pm = bd[k], pd[k]
                    if bm["median"] is None and pm["median"] is None:
                        continue
                    print(f"    {k:22s}: {bm['median']}/{bm['worst']} -> {pm['median']}/{pm['worst']}")
                print(f"    over100_runs          : {bd['over100_runs']} -> {pd['over100_runs']}")
    if "live_scan" in out["base"]:
        print(f"\n--- LIVE SCAN vs STUB (median / worst: base -> pr, golden_match={out.get('golden_match')}) ---")
        for vp in out["base"]["live_scan"]:
            bd, pd = out["base"]["live_scan"][vp], out["pr"]["live_scan"][vp]
            print(f"  [{vp}]")
            for k in ("first_progress_ms", "first_count_ms", "first_leak_wall_ms", "longest_block_ms", "cls"):
                bm, pm = bd[k], pd[k]
                print(f"    {k:22s}: {bm['median']}/{bm['worst']} -> {pm['median']}/{pm['worst']}")
    return out


def main():
    ap = argparse.ArgumentParser(description="Repeatable ultra/ benchmark (NFO).")
    ap.add_argument("--mode", choices=["all", "report", "live", "server"], default="all")
    ap.add_argument("--only-report", choices=["demo", "whale", "whale_warm"], default="")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--out", default="", help="Optional dir for screenshots")
    ap.add_argument("--json", default="", help="Optional path to write JSON summary")
    ap.add_argument("--ultra-dir", default="", help="Optional path to ultra/ tree to benchmark (for A/B runs)")
    ap.add_argument("--compare-ultra", default="", help="Base ultra/ dir for interleaved (base,pr,pr,base) A/B run")
    ap.add_argument("--save-golden", default="", help="Save live-scan output golden JSON")
    ap.add_argument("--check-golden", default="", help="Check live-scan output against golden JSON")
    args = ap.parse_args()
    if args.compare_ultra:
        _run_interleaved(args)
    else:
        run_benchmark(args)


if __name__ == "__main__":
    main()
