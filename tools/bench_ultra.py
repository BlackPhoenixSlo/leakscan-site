#!/usr/bin/env python3
"""Repeatable end-to-end timing benchmark for ultra/ (NFO).

Runs the real ultra/live_stream_site.py server locally on 127.0.0.1 with synthetic
fixtures only (never real creators, never real leak sites, no .env).

Measures median and worst of N runs per side (default 3) on:
  - desktop (1440x900, unthrottled)
  - phone   (390x844, 4x CPU slowdown + Fast 4G)

Flows:
  (a) Finished /s/<slug> report:
      - demo:       HANDOFF section 7 demo report (65 links, 4 *.example hosts)
      - whale:      cold server, 10,000 links over 60 *.example hosts + 40 local images + 36 CSE thumbs
      - whale_warm: warm session in server memory (exercises full SSE snapshot)
      Metrics: handle_total_visible_ms (exact final count + handle), first_image_ms,
               fully_rendered_ms (excluding deliberate 40x130ms renderShots stagger),
               fully_rendered_with_reveal_ms (including all 40 gallery reveals),
               longest_block_ms, tbt_ms, max_raf_gap_ms, cls, wire_bytes_total
  (b) Live scan against local stub server (12 *.example hosts):
      Start tapped -> first progress line -> first count>0 -> first leak on the wall.
  (c) Server micro-profile: interleaved runs of cold/warm endpoint latencies and internal functions.

Usage (on jaka, inside suite-slot):
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra.py --runs 3
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra.py --compare-ultra base-ultra --runs 4
"""
import argparse
import base64
import hashlib
import io
import json
import os
import pathlib
import select
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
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


def read_loadavg():
    try:
        a, b, c = os.getloadavg()
        return [round(a, 2), round(b, 2), round(c, 2)]
    except OSError:
        return []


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
    """Populate ultra_dir with HANDOFF demo report + synthetic 10k-link whale report."""
    (ultra_dir / ".live_sessions").mkdir(parents=True, exist_ok=True)
    (ultra_dir / "webscans").mkdir(parents=True, exist_ok=True)

    # 1. Demo report (HANDOFF section 7)
    shutil.copyfile(ultra_dir / "fixtures" / "demo.crawl.json",
                    ultra_dir / "webscans" / "webscan_demo.crawl.json")
    (ultra_dir / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator",
                    "prefix": "webscans/webscan_demo", "created": 1700000000}),
        encoding="utf-8",
    )

    # 2. Whale report: 10,000 links over 60 *.example hosts + 40 local images + 36 CSE thumbs.
    # Zipf exponent 2.4 gives ~422 capped links in /api/state (~51 KB) and ~1.3 MB warm /api/stream.
    asset_cache_dir.mkdir(parents=True, exist_ok=True)
    whale_prefix = "webscans/webscan_whale"
    hosts = [f"site{i:02d}.example" for i in range(1, 61)]

    weights = [1.0 / (i + 1.0) ** 2.4 for i in range(60)]
    wsum = sum(weights)
    counts = [max(1, int(round(10000 * w / wsum))) for w in weights]
    counts[0] += 10000 - sum(counts)

    crawl_records = []
    meta_lines = []
    direct_media_lines = []
    for hi, (dom, n) in enumerate(zip(hosts, counts)):
        n_pages = (n // 4) if n >= 4 else (1 if n >= 2 else 0)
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

    # 40 local 1200x900 gallery JPEGs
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

    # 36 base64 CSE thumbnails (~250-270 KB /api/assets)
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
# Local stub server + sitecustomize shim
# ---------------------------------------------------------------------------
SITECUSTOMIZE_CODE = r'''
import os, socket, urllib.parse, urllib.request

_STUB_PORT = int(os.environ.get("ULTRA_BENCH_STUB_PORT", "0") or 0)
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}

# Hard loopback-only guards: block all non-loopback sockets and DNS lookups in every mode.
_orig_connect = socket.socket.connect
def _guarded_connect(self, addr):
    if self.family != socket.AF_UNIX:
        host = addr[0] if isinstance(addr, tuple) else str(addr)
        if host not in _LOOPBACK:
            raise OSError(f"ultra-bench blocked non-loopback: {addr}")
    return _orig_connect(self, addr)
socket.socket.connect = _guarded_connect

_orig_getaddrinfo = socket.getaddrinfo
def _guarded_getaddrinfo(host, port, *a, **kw):
    h = (host or "").strip().lower() if isinstance(host, str) else ""
    if not h or h in _LOOPBACK:
        return _orig_getaddrinfo(host, port, *a, **kw)
    if _STUB_PORT and h.endswith(".example"):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 80)))]
    raise socket.gaierror(socket.EAI_NONAME, f"ultra-bench blocked DNS: {host}")
socket.getaddrinfo = _guarded_getaddrinfo

if _STUB_PORT:
    _orig_urlopen = urllib.request.urlopen

    def _is_example(url_or_req):
        u = url_or_req.full_url if isinstance(url_or_req, urllib.request.Request) else (
            url_or_req if isinstance(url_or_req, str) else "")
        return (urllib.parse.urlsplit(u).hostname or "").lower().endswith(".example")

    def _rewrite_example_url(url_or_req):
        if isinstance(url_or_req, urllib.request.Request):
            sp = urllib.parse.urlsplit(url_or_req.full_url)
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
        if _is_example(url):
            kw.pop("context", None)
        return _orig_urlopen(_rewrite_example_url(url), *a, **kw)

    urllib.request.urlopen = _stub_urlopen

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
                idx = int(hashlib.md5((host + path).encode()).hexdigest(), 16) % len(imgs)
                return self._send(200, "image/jpeg", imgs[idx])

            time.sleep(STUB_DELAY_HTML)
            segs = [s for s in path.split("/") if s]
            if "page=" in sp.query or "page" in segs:
                return self._send(404, "text/plain", b"not found")

            if len(segs) == 2 and segs[0] == "models":
                h = segs[1].lower()
                if "janedoee" not in h and "jdoeex" not in h:
                    return self._send(404, "text/plain", b"not found")
                title = ("janedoee / jdoeex Nude Leaks OnlyFans - Site01"
                         if host == "site01.example"
                         else f"{h} Nude Leaks OnlyFans - {host}")
                links = "".join(f'<a href="/models/{h}/{i}/">Post {i}</a>' for i in range(1, 3))
                media = "".join(
                    f'<img src="https://{host}/media/{h}-p0-{k}.jpg">' for k in range(1, 5)
                )
                body = f"<!doctype html><html><head><title>{title}</title></head><body><h1>{h} leaks</h1>{links}{media}</body></html>"
                return self._send(200, "text/html; charset=utf-8", body.encode())

            if len(segs) == 3 and segs[0] == "models" and segs[2].isdigit():
                h = segs[1].lower()
                idx = int(segs[2])
                if ("janedoee" not in h and "jdoeex" not in h) or idx < 1 or idx > 2:
                    return self._send(404, "text/plain", b"not found")
                media = "".join(
                    f'<img src="https://{host}/media/{h}-p{idx}-{k}.jpg">' for k in range(1, 4)
                )
                body = f"<!doctype html><html><head><title>{h} post {idx}</title></head><body>{media}</body></html>"
                return self._send(200, "text/html; charset=utf-8", body.encode())

            return self._send(404, "text/plain", b"not found")

    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), StubHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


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
                    return proc, err_fh, err_path, base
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
# Client-side observer script (LongTasks, CLS, rAF gap, EventSource timings)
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


def _write_fail_log(diag_box: list, fname: str, content: str) -> str:
    """Persist failure diagnostics even when --out was omitted (lazily creates a temp dir once)."""
    d = diag_box[0]
    if d is None:
        d = pathlib.Path(tempfile.mkdtemp(prefix="ultra-bench-fail-"))
        diag_box[0] = d
    d.mkdir(parents=True, exist_ok=True)
    p = d / fname
    p.write_text(content, encoding="utf-8")
    return str(p)


def _measure_report_open(browser, ultra_dir: pathlib.Path, shim_dir: pathlib.Path,
                         slug: str, expect: dict, vp_name: str, vp_size: dict, throttle: bool,
                         shot_path: pathlib.Path = None, warm_server: bool = False,
                         stub_port: int = 0, diag_box: list = None, tag: str = ""):
    """Open /s/<slug> in a fresh browser context."""
    proc, err_fh, err_path, base = start_ultra_server(
        ultra_dir, scan_enabled=False, stub_port=stub_port, shim_dir=shim_dir,
    )
    if warm_server:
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
    req_bytes = {}  # requestId -> {"path": str, "recv": int, "finished": int | None}
    ctx = None
    page = None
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

        def _on_req_will_send(params):
            u = params["request"]["url"]
            sp = urllib.parse.urlsplit(u)
            if sp.scheme in ("http", "https"):
                req_bytes[params["requestId"]] = {"path": sp.path or "/", "recv": 0, "finished": None}

        def _on_data_recv(params):
            rec = req_bytes.get(params["requestId"])
            if rec is not None:
                rec["recv"] += int(params.get("encodedDataLength") or 0)

        def _on_loading_finished(params):
            rec = req_bytes.get(params["requestId"])
            if rec is not None:
                rec["finished"] = int(params.get("encodedDataLength") or 0)

        cdp.on("Network.requestWillBeSent", _on_req_will_send)
        cdp.on("Network.dataReceived", _on_data_recv)
        cdp.on("Network.loadingFinished", _on_loading_finished)

        if throttle:
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
            cdp.send("Network.emulateNetworkConditions", FAST4G)

        page.goto(f"{base}/s/{slug}", wait_until="domcontentloaded", timeout=45000)

        metrics = page.evaluate(
            """(expect) => new Promise((resolve, reject) => {
                const M = {
                    firstNonzeroCountMs: null,
                    handleTotalVisibleMs: null,
                    firstImageMs: null,
                    fullyRenderedMs: null,
                    fullyRenderedWithRevealMs: null,
                };
                let settled = false, timer = null, poll = null, obs = null;
                const done = (err) => {
                    if (settled) return;
                    settled = true;
                    clearTimeout(timer); clearInterval(poll);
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

                    if (M.firstNonzeroCountMs === null && isDone && chipsTxt.includes(expect.handle) && hNum > 0) {
                        requestAnimationFrame(() => setTimeout(() => {
                            if (M.firstNonzeroCountMs === null) M.firstNonzeroCountMs = performance.now();
                        }, 0));
                    }
                    if (M.handleTotalVisibleMs === null && isDone && chipsTxt.includes(expect.handle) &&
                        hNum === expect.total && sNum === expect.domains) {
                        requestAnimationFrame(() => setTimeout(() => {
                            if (M.handleTotalVisibleMs === null) M.handleTotalVisibleMs = performance.now();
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

                    const barsOk = document.querySelectorAll('#bars .bar').length >= Math.min(22, expect.domains);
                    const groupsOk = document.querySelectorAll('#groups details.lg').length >= expect.domains;
                    const topOk = document.querySelectorAll('#toplist li').length >= Math.min(14, expect.domains);
                    const countOk = isDone && chipsTxt.includes(expect.handle) && hNum === expect.total && sNum === expect.domains;

                    let coreImgsOk = true;
                    if (expect.gimages > 0) {
                        const hImgs = document.querySelectorAll('#herofaces img');
                        if (hImgs.length < Math.min(8, expect.gimages)) coreImgsOk = false;
                        for (const im of hImgs) if (!imgLoaded(im)) { coreImgsOk = false; break; }
                        const wImgs = document.querySelectorAll('#livewall .wtile img');
                        if (wImgs.length < Math.min(20, expect.gimages)) coreImgsOk = false;
                        for (const im of wImgs) if (!imgLoaded(im)) { coreImgsOk = false; break; }
                    }
                    if (expect.cseSites > 0 && coreImgsOk) {
                        if (document.querySelectorAll('#gsites .grow').length < expect.cseSites) coreImgsOk = false;
                        if (document.querySelectorAll('#gstrip .gspanel').length < 1) coreImgsOk = false;
                    }
                    if (expect.gallery > 0 && coreImgsOk) {
                        const shotImgs = document.querySelectorAll('#shotgrid .shot img');
                        if (shotImgs.length < 1) coreImgsOk = false;
                        for (const im of shotImgs) {
                            const r = im.getBoundingClientRect();
                            if (r.width > 0 && r.top < window.innerHeight + 100 && !imgLoaded(im)) {
                                coreImgsOk = false; break;
                            }
                        }
                    }

                    if (M.fullyRenderedMs === null && countOk && barsOk && groupsOk && topOk && coreImgsOk) {
                        requestAnimationFrame(() => setTimeout(() => {
                            const now = performance.now();
                            if (M.firstNonzeroCountMs === null) M.firstNonzeroCountMs = now;
                            if (M.handleTotalVisibleMs === null) M.handleTotalVisibleMs = now;
                            if (M.firstImageMs === null && expect.hasImages) M.firstImageMs = now;
                            if (M.fullyRenderedMs === null) M.fullyRenderedMs = now;
                        }, 0));
                    }

                    let allRevealOk = coreImgsOk;
                    if (expect.gallery > 0 && allRevealOk) {
                        const shotEls = document.querySelectorAll('#shotgrid .shot');
                        if (shotEls.length < expect.gallery) allRevealOk = false;
                        if (allRevealOk) {
                            for (const im of document.querySelectorAll('#shotgrid .shot img')) {
                                const r = im.getBoundingClientRect();
                                if (r.width > 0 && r.top < window.innerHeight + 100 && !imgLoaded(im)) {
                                    allRevealOk = false; break;
                                }
                            }
                        }
                    }

                    if (M.fullyRenderedWithRevealMs === null && countOk && barsOk && groupsOk && topOk && allRevealOk) {
                        requestAnimationFrame(() => setTimeout(() => {
                            const now = performance.now();
                            if (M.firstNonzeroCountMs === null) M.firstNonzeroCountMs = now;
                            if (M.handleTotalVisibleMs === null) M.handleTotalVisibleMs = now;
                            if (M.firstImageMs === null && expect.hasImages) M.firstImageMs = now;
                            if (M.fullyRenderedMs === null) M.fullyRenderedMs = now;
                            M.fullyRenderedWithRevealMs = now;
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

        # Wait 2.0s post-render settle window to catch late LongTasks (buildCard popup at 1500ms) and CLS
        page.wait_for_timeout(2000)

        # Read LongTasks and CLS BEFORE taking screenshots so screenshot/popup clicks cannot pollute them.
        diag = page.evaluate("""() => {
            const B = window.__UBENCH;
            const durs = B.longTasks.map(x => x.dur);
            const longest = durs.length ? Math.max(...durs) : 0;
            const tbt = durs.reduce((a, d) => a + Math.max(0, d - 50), 0);
            const over100 = durs.filter(d => d > 100).length;
            const domNodes = document.getElementsByTagName('*').length;
            const replayPoolSize = typeof replayPool === 'function' ? replayPool().length : null;
            const sitePanels = document.querySelectorAll('#siteshotgrids .gspanel[data-host]').length;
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
                replay_pool_size: replayPoolSize,
                site_panels: sitePanels,
            };
        }""")

        wire_by_path = {}
        for rec in req_bytes.values():
            n = rec["finished"] if rec["finished"] is not None else rec["recv"]
            if n > 0:
                wire_by_path[rec["path"]] = wire_by_path.get(rec["path"], 0) + n
        wire_total = sum(wire_by_path.values())

        if shot_path is not None:
            shot_path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_path))
            if page.locator("#cardpop.show").count() > 0:
                page.click("#cardclose")
                page.wait_for_timeout(150)
                page.screenshot(path=str(shot_path.with_name(shot_path.stem + "-report.png")))

        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"bench attempted non-loopback requests: {non_loopback[:5]}")

        return {
            "first_nonzero_count_ms": round(metrics["firstNonzeroCountMs"], 1) if metrics["firstNonzeroCountMs"] is not None else None,
            "handle_total_visible_ms": round(metrics["handleTotalVisibleMs"], 1) if metrics["handleTotalVisibleMs"] is not None else None,
            "first_image_ms": round(metrics["firstImageMs"], 1) if metrics["firstImageMs"] is not None else None,
            "fully_rendered_ms": round(metrics["fullyRenderedMs"], 1) if metrics["fullyRenderedMs"] is not None else None,
            "fully_rendered_with_reveal_ms": round(metrics["fullyRenderedWithRevealMs"], 1) if metrics["fullyRenderedWithRevealMs"] is not None else None,
            "longest_block_ms": diag["longest_block_ms"],
            "tbt_ms": diag["tbt_ms"],
            "longtask_count": diag["longtask_count"],
            "over100_count": diag["over100_count"],
            "max_raf_gap_ms": diag["max_raf_gap_ms"],
            "cls": diag["cls"],
            "dom_nodes": diag["dom_nodes"],
            "replay_pool_size": diag["replay_pool_size"],
            "site_panels": diag["site_panels"],
            "sse_open_ms": diag["sse_open_ms"],
            "sse_snapshot_ms": diag["sse_snapshot_ms"],
            "sse_first_batch_ms": diag["sse_first_batch_ms"],
            "wire_bytes_total": wire_total,
            "wire_by_path": wire_by_path,
            "long_tasks_sample": diag["long_tasks"],
            "cls_entries_sample": diag["cls_entries"],
        }
    except Exception as exc:
        dom_info = ""
        if page is not None:
            try:
                dom_info = page.evaluate("() => JSON.stringify({url: location.href, cls: document.body.className, h: document.getElementById('h_leaks')?.textContent, wall: document.querySelectorAll('#livewall .wtile').length, shots: document.querySelectorAll('#shotgrid .shot').length})")
            except Exception:
                pass
        err_fh.flush()
        srv_err = err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
        log_path = ""
        if diag_box is not None:
            log_path = _write_fail_log(
                diag_box, f"fail-report-{tag or vp_name}.log",
                f"ERROR: {exc}\nDOM: {dom_info}\n\n=== SERVER.ERR ===\n{srv_err}\n",
            )
        suffix = f" | log={log_path}" if log_path else ""
        raise RuntimeError(f"{exc} | DOM={dom_info} | srv_err_tail={srv_err[-400:]!r}{suffix}") from exc
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        stop_proc(proc, err_fh)


def _measure_live_scan(browser, shim_dir: pathlib.Path,
                       stub_port: int, vp_name: str, vp_size: dict, throttle: bool,
                       wait_complete: bool = False, shot_dir: pathlib.Path = None,
                       ultra_src: pathlib.Path = ULTRA_SRC, diag_box: list = None,
                       tag: str = ""):
    """Flow (b): Start tapped -> first progress line -> first count>0 -> first leak on the wall."""
    tmp = tempfile.TemporaryDirectory(prefix="ultra-live-")
    ultra_dir = pathlib.Path(tmp.name) / "ultra"
    copy_ultra_tree(ultra_dir, ultra_src=ultra_src)
    write_stub_detection_map(ultra_dir, n_hosts=12)
    proc, err_fh, err_path, base = start_ultra_server(ultra_dir, scan_enabled=True, stub_port=stub_port, shim_dir=shim_dir)
    non_loopback = []
    golden_out = None
    page = None
    ctx = None
    slug = ""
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
        slug = page.evaluate("() => (location.pathname.match(/^\\/s\\/([A-Za-z0-9_-]+)/) || [])[1] || ''")

        # Read LongTasks and CLS BEFORE wait_complete and screenshots so golden waits never inflate CLS.
        diag = page.evaluate("""() => {
            const B = window.__UBENCH;
            const durs = B.longTasks.map(x => x.dur);
            return {
                longest_block_ms: durs.length ? Math.max(...durs) : 0,
                cls: Number(B.cls.toFixed(4)),
            };
        }""")

        if wait_complete:
            page.wait_for_function("() => document.body.classList.contains('scandone')", timeout=60000)
            st = None
            for _ in range(60):
                st = json.loads(urllib.request.urlopen(f"{base}/api/state?job={slug}", timeout=10).read())
                if not (st.get("scan") or {}).get("running") and (st.get("report") or {}).get("phase") == "done":
                    break
                time.sleep(0.1)
            links_txt = urllib.request.urlopen(f"{base}/api/links?job={slug}", timeout=10).read().decode("utf-8")
            links = sorted(ln.strip() for ln in links_txt.splitlines() if ln.strip() and not ln.startswith("#"))
            golden_out = {
                "total": st["report"]["total"],
                "likely": st["report"]["likely"],
                "possible": st["report"]["possible"],
                "direct_media": st["report"]["direct_media"],
                "domains": sorted([d["domain"], d["n"]] for d in st["report"]["domains"]),
                "links_count": len(links),
                "links": links,
            }

        if shot_dir is not None:
            page.screenshot(path=str(shot_dir / f"live-{vp_name}-settled.png"))

        if slug and not wait_complete:
            try:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/scan/cancel?job={slug}", data=b"", method="POST"),
                    timeout=5,
                ).read()
            except Exception:
                pass
        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"live bench attempted non-loopback requests: {non_loopback[:5]}")
        return {
            "first_progress_ms": round(m["firstProgressMs"], 1),
            "first_count_ms": round(m["firstCountMs"], 1),
            "first_leak_wall_ms": round(m["firstLeakWallMs"], 1),
            "longest_block_ms": diag["longest_block_ms"],
            "cls": diag["cls"],
        }, golden_out
    except Exception as exc:
        scanlog = ""
        dom_info = ""
        if page is not None:
            try:
                scanlog = page.evaluate("() => document.getElementById('scanlog')?.textContent || ''")
                dom_info = page.evaluate("() => JSON.stringify({url: location.href, cls: document.body.className, h: document.getElementById('h_leaks')?.textContent, wall: document.querySelectorAll('#livewall .wtile').length})")
            except Exception:
                pass
        err_fh.flush()
        srv_err = err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
        log_path = ""
        if diag_box is not None:
            log_path = _write_fail_log(
                diag_box, f"fail-live-{tag or vp_name}.log",
                f"ERROR: {exc}\nDOM: {dom_info}\n\n=== SCANLOG ===\n{scanlog}\n\n=== SERVER.ERR ===\n{srv_err}\n",
            )
        suffix = f" | log={log_path}" if log_path else ""
        raise RuntimeError(f"{exc} | DOM={dom_info} | scanlog_tail={scanlog[-400:]!r} | srv_err_tail={srv_err[-400:]!r}{suffix}") from exc
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        stop_proc(proc, err_fh)
        tmp.cleanup()


def run_server_profile_once(ultra_dir: pathlib.Path, shim_dir: pathlib.Path):
    """Single sample of internal report/thumb functions and cold HTTP endpoints on whale."""
    out = {}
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
t_load_cold, _ = ms(lambda: L.load_crawl(os.path.join(L.HERE, pfx + ".crawl.json")))
t_load_warm, _ = ms(lambda: L.load_crawl(os.path.join(L.HERE, pfx + ".crawl.json")))
t_cse, _ = ms(lambda: L._cse_json(pfx))
t_cat, cat = ms(lambda: L.build_catalog(adir, pfx))
t_rep_meta, rep = ms(lambda: L.build_report(adir, pfx))
t_rep_crawl, _ = ms(lambda: L._report_from_crawl(os.path.join(L.HERE, pfx + ".crawl.json"), aliases=["janedoee", "janedoe.fit", "jdoeex"]))
t_links, lks = ms(lambda: L.full_links(pfx))
t_json_full, _ = ms(lambda: json.dumps(rep).encode("utf-8"))

gal = cat["gallery"]
t_thumb1, (_ct, b1) = ms(lambda: L.asset_bytes(os.path.join(L.HERE, gal[0]["src"]), ".jpg", 520))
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

    proc, err_fh, _err_path, base = start_ultra_server(ultra_dir, scan_enabled=False, shim_dir=shim_dir)
    try:
        def timed_get(path):
            req = urllib.request.Request(base + path, headers={"Accept-Encoding": "gzip"})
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
        time.sleep(0.5)
        ep["api_state_warm"] = timed_get("/api/state?job=whaleRep0001")
        ep["api_assets"] = timed_get("/api/assets?job=whaleRep0001")
        ep["asset_w520_cold"] = timed_get("/asset?p=webscans/webscan_whale_gallery_imgs/site01-example.jpg&w=520")
        ep["asset_w520_warm"] = timed_get("/asset?p=webscans/webscan_whale_gallery_imgs/site01-example.jpg&w=520")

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
        finally:
            s.close()
        ep["api_stream_5s"] = {
            "first_event_ms": first_event_ms,
            "wire_bytes_5s": stream_bytes,
            "encoding": enc,
        }
        out["endpoints"] = ep
    finally:
        stop_proc(proc, err_fh)
    return out


def _aggregate_server_profiles(samples):
    fn_keys = list(samples[0]["functions"].keys())
    funcs = {k: _summary([s["functions"][k] for s in samples]) for k in fn_keys}
    ep_keys = list(samples[0]["endpoints"].keys())
    eps = {}
    for k in ep_keys:
        e0 = samples[0]["endpoints"][k]
        rec = {}
        for f, v in e0.items():
            if isinstance(v, (int, float)) or v is None:
                rec[f] = _summary([s["endpoints"][k].get(f) for s in samples])
            else:
                rec[f] = v
        eps[k] = rec
    return {"functions": funcs, "endpoints": eps}


def _schedule(compare: bool, runs_per_side: int):
    """Build run schedule: single-side ['pr'] * N, or ABBA interleaved with N runs per side."""
    if not compare:
        return ["pr"] * max(1, runs_per_side)
    # ABBA pairs give 2 runs/side per pair; handle odd runs_per_side cleanly with a final AB.
    order = []
    rem = max(1, runs_per_side)
    while rem >= 2:
        order.extend(["base", "pr", "pr", "base"])
        rem -= 2
    if rem == 1:
        order.extend(["base", "pr"])
    return order


def run_benchmark(args):
    from playwright.sync_api import sync_playwright

    prev_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    t_start = time.perf_counter()
    compare = bool(args.compare_ultra)
    sides = ("base", "pr") if compare else ("pr",)
    order = _schedule(compare, args.runs)

    tmp = tempfile.TemporaryDirectory(prefix="ultra-bench-")
    tmp_path = pathlib.Path(tmp.name)
    asset_cache = tmp_path / "asset_cache"
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    (shim_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_CODE, encoding="utf-8")

    srcs = {"pr": pathlib.Path(args.ultra_dir).resolve() if args.ultra_dir else ULTRA_SRC}
    if compare:
        srcs["base"] = pathlib.Path(args.compare_ultra).resolve()

    dirs = {}
    for side in sides:
        d = tmp_path / f"ultra_{side}"
        copy_ultra_tree(d, ultra_src=srcs[side])
        populate_demo_and_whale(d, asset_cache)
        dirs[side] = d

    diag_box = [pathlib.Path(args.out) if args.out else None]
    results = {
        "mode": args.mode,
        "compare": compare,
        "runs_per_side": args.runs,
        "order": order,
        "loadavg_start": read_loadavg(),
        "errors": [],
    }
    for side in sides:
        results[side] = {}

    stub_srv = None
    goldens = {}
    had_failure = False

    try:
        if args.mode in ("all", "server"):
            srv_bucket = {side: [] for side in sides}
            for side in order:
                srv_bucket[side].append(run_server_profile_once(dirs[side], shim_dir))
            for side in sides:
                results[side]["server_profile"] = _aggregate_server_profiles(srv_bucket[side])

        if args.mode in ("all", "report", "live"):
            stub_srv, stub_port = start_stub_server(asset_cache)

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

                    for side in sides:
                        results[side]["reports"] = {}
                    for rname, slug, is_warm, expect in report_specs:
                        for side in sides:
                            results[side]["reports"][rname] = {}
                        for vp_name, vp_size, throttle in VIEWPORTS:
                            bucket = {side: [] for side in sides}
                            seen_shot = set()
                            for run_i, side in enumerate(order):
                                shot = None
                                if args.out and side not in seen_shot:
                                    seen_shot.add(side)
                                    prefix = f"{side}-" if compare else ""
                                    shot = pathlib.Path(args.out) / f"{prefix}{rname}-{vp_name}.png"
                                try:
                                    bucket[side].append(_measure_report_open(
                                        browser, dirs[side], shim_dir, slug, expect,
                                        vp_name, vp_size, throttle, shot_path=shot, warm_server=is_warm,
                                        stub_port=stub_port, diag_box=diag_box,
                                        tag=f"{side}-{rname}-{vp_name}-{run_i}",
                                    ))
                                except Exception as exc:
                                    had_failure = True
                                    results["errors"].append(f"report/{side}/{rname}/{vp_name}#{run_i}: {exc}")
                            keys = [
                                "first_nonzero_count_ms", "handle_total_visible_ms", "first_image_ms",
                                "fully_rendered_ms", "fully_rendered_with_reveal_ms",
                                "longest_block_ms", "tbt_ms", "max_raf_gap_ms",
                                "cls", "wire_bytes_total", "dom_nodes",
                                "replay_pool_size", "site_panels",
                                "sse_open_ms", "sse_snapshot_ms", "sse_first_batch_ms",
                            ]
                            for side in sides:
                                rows = bucket[side]
                                agg = {k: _summary([r[k] for r in rows]) for k in keys}
                                agg["over100_runs"] = [r["over100_count"] for r in rows]
                                agg["wire_by_path_run0"] = rows[0]["wire_by_path"] if rows else {}
                                agg["long_tasks_run0"] = rows[0]["long_tasks_sample"] if rows else []
                                agg["cls_entries_run0"] = rows[0]["cls_entries_sample"] if rows else []
                                results[side]["reports"][rname][vp_name] = agg

                if args.mode in ("all", "live"):
                    for side in sides:
                        results[side]["live_scan"] = {}
                    need_golden = compare or bool(args.save_golden or args.check_golden)
                    for vp_name, vp_size, throttle in VIEWPORTS:
                        bucket = {side: [] for side in sides}
                        seen_shot = set()
                        for run_i, side in enumerate(order):
                            want_complete = (vp_name == "desktop" and side not in goldens and need_golden)
                            shot_d = None
                            if args.out and side not in seen_shot:
                                seen_shot.add(side)
                                shot_d = (pathlib.Path(args.out) / side) if compare else pathlib.Path(args.out)
                            try:
                                row, g_out = _measure_live_scan(
                                    browser, shim_dir, stub_port, vp_name, vp_size, throttle,
                                    wait_complete=want_complete, shot_dir=shot_d,
                                    ultra_src=srcs[side], diag_box=diag_box, tag=f"{side}-{vp_name}-{run_i}",
                                )
                                bucket[side].append(row)
                                if g_out is not None:
                                    goldens[side] = g_out
                            except Exception as exc:
                                had_failure = True
                                results["errors"].append(f"live/{side}/{vp_name}#{run_i}: {exc}")
                        keys = ["first_progress_ms", "first_count_ms", "first_leak_wall_ms",
                                "longest_block_ms", "cls"]
                        for side in sides:
                            results[side]["live_scan"][vp_name] = {
                                k: _summary([r[k] for r in bucket[side]]) for k in keys
                            }
                browser.close()
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        if stub_srv is not None:
            stub_srv.shutdown()
            stub_srv.server_close()
        tmp.cleanup()

    results["loadavg_end"] = read_loadavg()
    results["elapsed_s"] = round(time.perf_counter() - t_start, 1)

    def _golden_diff(a, b):
        diffs = []
        for k in sorted(set(a) | set(b)):
            if a.get(k) != b.get(k):
                if k == "links":
                    sa, sb = set(a.get(k) or []), set(b.get(k) or [])
                    diffs.append(f"links(+{len(sb - sa)}/-{len(sa - sb)})")
                else:
                    diffs.append(f"{k}:{a.get(k)}!={b.get(k)}")
        return ", ".join(diffs)

    if compare and "base" in goldens and "pr" in goldens:
        results["golden_match"] = (goldens["base"] == goldens["pr"])
        if not results["golden_match"]:
            had_failure = True
            results["errors"].append(
                f"GOLDEN MISMATCH between base and pr: {_golden_diff(goldens['base'], goldens['pr'])}"
            )

    if args.save_golden:
        if "pr" not in goldens:
            had_failure = True
            results["errors"].append("--save-golden requested but no live scan golden was captured")
        else:
            gp = pathlib.Path(args.save_golden)
            gp.parent.mkdir(parents=True, exist_ok=True)
            gp.write_text(json.dumps(goldens["pr"], indent=2, sort_keys=True), encoding="utf-8")

    if args.check_golden:
        if "pr" not in goldens:
            had_failure = True
            results["errors"].append("--check-golden requested but no live scan golden was captured")
        else:
            gold = json.loads(pathlib.Path(args.check_golden).read_text(encoding="utf-8"))
            if goldens["pr"] != gold:
                had_failure = True
                results["errors"].append(f"GOLDEN MISMATCH: {_golden_diff(gold, goldens['pr'])}")
            else:
                print(f"GOLDEN OK: {goldens['pr']['total']} links across {len(goldens['pr']['domains'])} sites match.")

    if diag_box[0] is not None and had_failure:
        results["diag_dir"] = str(diag_box[0])

    if args.json:
        jp = pathlib.Path(args.json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(results, indent=2), encoding="utf-8")

    print_report(results)
    if had_failure:
        if diag_box[0] is not None:
            print(f"Failure logs written to: {diag_box[0]}", file=sys.stderr)
        for err in results["errors"]:
            print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(1)
    return results


def _fmt_s(m):
    if not m or m.get("median") is None:
        return "n/a"
    return f"{m['median']} / {m['worst']}"


def print_report(res):
    compare = res["compare"]
    hdr = f"INTERLEAVED A/B ({res['order']})" if compare else f"SINGLE ({res['runs_per_side']} runs)"
    print(f"\n=== Ultra Benchmark {hdr}, mode={res['mode']}, load={res['loadavg_start']}->{res['loadavg_end']}, elapsed {res['elapsed_s']}s ===")

    if "server_profile" in res["pr"]:
        print("\n--- SERVER MICRO-PROFILE (median / worst) ---")
        pf = res["pr"]["server_profile"]["functions"]
        bf = res["base"]["server_profile"]["functions"] if compare else None
        for k in pf:
            if compare:
                print(f"  {k:32s}: {_fmt_s(bf[k])} -> {_fmt_s(pf[k])}")
            else:
                v = pf[k]
                flag = "  <-- >20ms" if (k.endswith("_ms") and v["median"] is not None and v["median"] > 20) else ""
                print(f"  {k:32s}: {_fmt_s(v)}{flag}")
        pe = res["pr"]["server_profile"]["endpoints"]
        be = res["base"]["server_profile"]["endpoints"] if compare else None
        print("  Endpoints:")
        for k in pe:
            def _ep_str(e):
                parts = []
                for f, v in e.items():
                    parts.append(f"{f}={_fmt_s(v)}" if isinstance(v, dict) else f"{f}={v}")
                return " ".join(parts)
            if compare:
                print(f"    {k:18s}: {_ep_str(be[k])} -> {_ep_str(pe[k])}")
            else:
                print(f"    {k:18s}: {_ep_str(pe[k])}")

    if "reports" in res["pr"]:
        for rname in res["pr"]["reports"]:
            print(f"\n--- REPORT OPEN: {rname.upper()} (median / worst) ---")
            for vp in res["pr"]["reports"][rname]:
                pd = res["pr"]["reports"][rname][vp]
                bd = res["base"]["reports"][rname][vp] if compare else None
                print(f"  [{vp}]")
                rows = [
                    ("handle+total visible (ms)", "handle_total_visible_ms"),
                    ("first nonzero count  (ms)", "first_nonzero_count_ms"),
                    ("first image          (ms)", "first_image_ms"),
                    ("fully rendered       (ms)", "fully_rendered_ms"),
                    ("full + 40x130 reveal (ms)", "fully_rendered_with_reveal_ms"),
                    ("longest block        (ms)", "longest_block_ms"),
                    ("TBT                  (ms)", "tbt_ms"),
                    ("max rAF gap          (ms)", "max_raf_gap_ms"),
                    ("layout shift (CLS)       ", "cls"),
                    ("wire bytes total         ", "wire_bytes_total"),
                    ("replay pool size         ", "replay_pool_size"),
                    ("site panels              ", "site_panels"),
                ]
                for label, key in rows:
                    if pd[key]["median"] is None and (not compare or bd[key]["median"] is None):
                        continue
                    if compare:
                        print(f"    {label}: {_fmt_s(bd[key])} -> {_fmt_s(pd[key])}")
                    else:
                        print(f"    {label}: {_fmt_s(pd[key])}")
                if compare:
                    print(f"    over100_runs             : {bd['over100_runs']} -> {pd['over100_runs']}")
                else:
                    print(f"    over100_runs / DOM nodes : {pd['over100_runs']} / {pd['dom_nodes']['median']}")
                    print(f"    wire by path (run0)      : {pd['wire_by_path_run0']}")

    if "live_scan" in res["pr"]:
        gm = f", golden_match={res.get('golden_match')}" if compare else ""
        print(f"\n--- LIVE SCAN vs STUB (median / worst{gm}) ---")
        for vp in res["pr"]["live_scan"]:
            pd = res["pr"]["live_scan"][vp]
            bd = res["base"]["live_scan"][vp] if compare else None
            print(f"  [{vp}]")
            for label, key in [
                ("Start -> first progress (ms)", "first_progress_ms"),
                ("Start -> first count>0  (ms)", "first_count_ms"),
                ("Start -> first leak wall(ms)", "first_leak_wall_ms"),
                ("longest block           (ms)", "longest_block_ms"),
                ("layout shift (CLS)          ", "cls"),
            ]:
                if compare:
                    print(f"    {label}: {_fmt_s(bd[key])} -> {_fmt_s(pd[key])}")
                else:
                    print(f"    {label}: {_fmt_s(pd[key])}")


def main():
    ap = argparse.ArgumentParser(description="Repeatable ultra/ benchmark (NFO).")
    ap.add_argument("--mode", choices=["all", "report", "live", "server"], default="all")
    ap.add_argument("--only-report", choices=["demo", "whale", "whale_warm"], default="")
    ap.add_argument("--runs", type=int, default=3, help="Runs per side (ABBA interleaved with --compare-ultra)")
    ap.add_argument("--out", default="", help="Optional dir for screenshots and failure logs")
    ap.add_argument("--json", default="", help="Optional path to write JSON summary")
    ap.add_argument("--ultra-dir", default="", help="Optional path to ultra/ tree to benchmark")
    ap.add_argument("--compare-ultra", default="", help="Base ultra/ dir for interleaved ABBA A/B run")
    ap.add_argument("--save-golden", default="", help="Save live-scan output golden JSON")
    ap.add_argument("--check-golden", default="", help="Check live-scan output against golden JSON")
    args = ap.parse_args()
    run_benchmark(args)


if __name__ == "__main__":
    main()
