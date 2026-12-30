#!/usr/bin/env python3
"""Repeatable end-to-end timing benchmark for the Abolita free scan (NFO).

Runs the REAL app/public_app.py server locally serving site/ on 127.0.0.1 with all
upstreams (Google CSE, alias leak pages, Instagram/OG, DeepSeek LLM, leakshaven,
thumbnails) faked at the wire with fixed, realistic delays and a loopback-only socket
guard.

Measures median and worst of N runs (default 5) on:
  - phone   (390x844, 4x CPU slowdown + Chrome DevTools Fast 4G)
  - desktop (1440x900, unthrottled)

For two flows:
  1) live_scan:     tap "Scan now" on / -> first real result visible -> full report card painted
  2) stored_report: open /scan/?r=<slug> -> report painted

Splits every run into:
  - client before request  (real code)
  - server before upstream (real code)
  - waiting on upstream    (separated into fake upstream delay vs real server code between calls)
  - server after upstream  (real code)
  - client render          (real code)

Usage (on jaka):
  cd ~/leakscan-tmp/nfo && nice -n 10 uv run --with playwright python tools/bench_scan.py --runs 5
"""
import argparse
import hashlib
import io
import json
import os
import pathlib
import re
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
HANDLE = "mira.example"
FAST4G = {
    "offline": False,
    "latency": 165,
    "downloadThroughput": 9e6 / 8 * 0.9,
    "uploadThroughput": 1.5e6 / 8 * 0.9,
}
VIEWPORTS = (
    ("phone", {"width": 390, "height": 844}, True),
    ("desktop", {"width": 1440, "height": 900}, False),
)

# Fixed, realistic upstream delays (seconds), scaled so 5 runs x 2 viewports finishes in ~60s.
DELAYS = {
    "cse": 0.20,         # Google Custom Search API
    "alias_page": 0.18,  # Leak page HTML fetch (up to 4 in parallel)
    "profile": 0.22,     # Instagram / OG profile fetch
    "llm": 0.45,         # DeepSeek profile extraction
    "leakshaven": 0.15,  # leakshaven.com suggest + content (2 calls)
    "thumb": 0.04,       # Google gstatic thumbnail fetch
}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def union_ms(intervals, lo=None, hi=None):
    """Wall-clock union length (ms) of [start, end] monotonic intervals clipped to [lo, hi]."""
    clipped = []
    for a, b in intervals:
        if lo is not None:
            a = max(a, lo)
        if hi is not None:
            b = min(b, hi)
        if b > a:
            clipped.append((a, b))
    if not clipped:
        return 0.0
    clipped.sort()
    total = 0.0
    cur_a, cur_b = clipped[0]
    for a, b in clipped[1:]:
        if a <= cur_b:
            cur_b = max(cur_b, b)
        else:
            total += cur_b - cur_a
            cur_a, cur_b = a, b
    total += cur_b - cur_a
    return total * 1000.0


def build_cse_pool():
    """Deterministic pool of 60 realistic leak + social items across 25 domains with gstatic thumbs."""
    items = [
        {
            "title": "Mira Example (@mira.example) • Instagram photos and videos",
            "link": "https://www.instagram.com/mira.example/",
            "snippet": "12.5K Followers, 310 Following, 214 Posts - See Instagram photos and videos from Mira Example",
        },
        {
            "title": "Mira Example (@mira.example) | TikTok",
            "link": "https://www.tiktok.com/@mira.example",
            "snippet": "Watch the latest videos from Mira Example.",
        },
        {
            "title": "mira.example | Linktree",
            "link": "https://linktr.ee/mira.example",
            "snippet": "Ceramics, travel diaries and studio vlogs.",
        },
    ]
    domains = [
        "leakvault.example", "fapmirror.example", "nudebay.example", "creatorleaks.example",
        "onlydump.example", "tubepirate.example", "pixhoard.example", "camrip.example",
        "modeldrop.example", "vidstash.example", "fanarchive.example", "clipvault.example",
        "picmirror.example", "hotgallery.example", "leakhub.example", "mediafap.example",
        "sharepack.example", "imgdump.example", "viddump.example", "gallerybox.example",
        "fansrip.example", "snapleak.example", "streamrip.example", "postarchive.example",
        "clubmirror.example",
    ]
    for i in range(60):
        dom = domains[i % len(domains)]
        is_vid = (i % 7 == 0)
        kind_path = "videos" if is_vid else ("gallery" if i % 2 == 0 else "model")
        thumb_id = f"BENCH{i % 24:04d}thumb"
        pm = {"cse_thumbnail": [{"src": f"https://encrypted-tbn0.gstatic.com/images?q=tbn:{thumb_id}"}]}
        if is_vid:
            pm["videoobject"] = [{"name": f"mira.example video {i}"}]
        items.append({
            "title": f"mira.example {'video clip' if is_vid else 'leaks gallery'} #{i + 1} - {dom.split('.')[0].title()}",
            "link": f"https://{dom}/{kind_path}/{1000 + i}/mira-example",
            "snippet": f"mira.example free {'video' if is_vid else 'photos'} on {dom}.",
            "pagemap": pm,
        })
    return items


# ---------------------------------------------------------------------------
# Subprocess server (--serve): real app/public_app.py + delayed wire stubs
# ---------------------------------------------------------------------------
def run_server(port, data_dir):
    # Exit automatically if the parent process dies (stdin pipe EOF).
    def _watch_parent():
        try:
            sys.stdin.buffer.read()
        except Exception:
            pass
        os._exit(0)

    threading.Thread(target=_watch_parent, daemon=True).start()
    sys.path[:0] = [str(ROOT / "app"), str(ROOT / "app" / "tests")]
    os.environ.update(
        GOOGLE_API_KEY="bench-fake",
        GOOGLE_CSE_ID="bench-fake",
        DEEPSEEK_API_KEY="bench-fake",
        DATA_DIR=data_dir,
        PUBLIC_DB=os.path.join(data_dir, "public.db"),
        SITE_DIR=str(ROOT / "site"),
        SCAN_REUSE_TTL="0",
        PROFILE_CSE_EXTRA="0",
        LEAKSHAVEN_ENABLED="1",
        ALIAS_ENRICH="1",
        MEDIA_ENABLED="0",
    )

    # Hard loopback-only socket guard: nothing ever leaves this machine.
    real_connect = socket.socket.connect

    def guarded_connect(self, addr):
        if self.family != socket.AF_UNIX and addr[0] not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(f"bench blocked non-loopback: {addr}")
        return real_connect(self, addr)

    socket.socket.connect = guarded_connect

    import alias_enrich
    import chat_proxy
    import cse_scanner
    import db
    import leakshaven
    import leakshaven_stub
    import media_gather
    import profile_extract
    import public_app
    import ratelimit
    import thumb_sheet
    import upstream_stub
    import web_common as wc
    from test_profile import FakeFetch, ig_routes

    # Shared per-request telemetry (one active benchmark request at a time).
    lock = threading.Lock()
    state = {
        "scan": None,
        "result_get": None,
        "last_payload": None,
    }

    def _new_scan_rec():
        return {
            "t_req_start": time.perf_counter(),
            "t_first_upstream": None,
            "t_last_upstream_end": None,
            "t_first_partial_sse": None,
            "t_result_sse": None,
            "t_req_end": None,
            "fake_sleeps": [],
            "calls": {"cse": 0, "alias_page": 0, "profile": 0, "llm": 0, "leakshaven": 0, "thumb": 0},
        }

    def _mark_upstream(kind, sleep_s):
        t0 = time.perf_counter()
        with lock:
            rec = state["scan"]
            if rec is not None:
                if rec["t_first_upstream"] is None:
                    rec["t_first_upstream"] = t0
                rec["calls"][kind] = rec["calls"].get(kind, 0) + 1
        if sleep_s > 0:
            time.sleep(sleep_s)
        t1 = time.perf_counter()
        with lock:
            rec = state["scan"]
            if rec is not None and rec["t_result_sse"] is None:
                if sleep_s > 0:
                    rec["fake_sleeps"].append((t0, t1))
                rec["t_last_upstream_end"] = t1

    # Load real showcase portrait images so E.isPhoto passes them realistically.
    img_dir = ROOT / "site" / "showcase" / "imgs" / "720"
    thumb_bytes = sorted(p.read_bytes() for p in img_dir.glob("*.webp")) if img_dir.is_dir() else []
    if not thumb_bytes:
        thumb_bytes = [upstream_stub.synth(200, 250, 1)]

    # 1) Delayed CSE + DeepSeek stub HTTP server
    cse_pool = build_cse_pool()

    class BenchUpstreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q", [""])[0]
            _mark_upstream("cse", DELAYS["cse"])
            excl = {tok[6:].lower() for tok in q.split() if tok.startswith("-site:")}
            matched = []
            for it in cse_pool:
                host = (urllib.parse.urlparse(it["link"]).hostname or "").lower()
                if host.startswith("www."):
                    host = host[4:]
                if any(host == e or host.endswith("." + e) for e in excl):
                    continue
                matched.append(it)
                if len(matched) >= 10:
                    break
            self._send({"searchInformation": {"totalResults": "1240"}, "items": matched})

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            _ = self.rfile.read(n)
            _mark_upstream("llm", DELAYS["llm"])
            self._send({
                "choices": [{"message": {"role": "assistant", "content": json.dumps(upstream_stub.VALID)}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 200},
            })

    up_srv = ThreadingHTTPServer(("127.0.0.1", 0), BenchUpstreamHandler)
    up_srv.daemon_threads = True
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()
    up_base = f"http://127.0.0.1:{up_srv.server_address[1]}"

    # 2) Delayed leakshaven stub HTTP server
    class BenchLeakshavenHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            _mark_upstream("leakshaven", DELAYS["leakshaven"])
            if u.path == "/content/suggest":
                sug = [{
                    "title": "Mira Example",
                    "modelId": leakshaven_stub.MODEL,
                    "matchedSearch": HANDLE,
                    "matchedSource": "instagram",
                }]
                return self._send(sug)
            if u.path == "/content":
                content = {
                    "content": [
                        leakshaven_stub._pack(1, title="Mira Example pack 1", modelId=leakshaven_stub.MODEL),
                        leakshaven_stub._pack(2, title="Mira Example pack 2", modelId=leakshaven_stub.MODEL),
                    ],
                    "count": 2,
                    "richProfileId": leakshaven_stub.MODEL,
                    "richProfileName": "Mira Example",
                }
                return self._send(content)
            self._send({"content": []})

    lsv_srv = ThreadingHTTPServer(("127.0.0.1", 0), BenchLeakshavenHandler)
    lsv_srv.daemon_threads = True
    threading.Thread(target=lsv_srv.serve_forever, daemon=True).start()
    lsv_base = f"http://127.0.0.1:{lsv_srv.server_address[1]}"

    # 3) Delayed alias leak page fetcher (4 pages fetched in parallel by alias_enrich)
    leak_html = (
        b"<!doctype html><html><head><title>mira.example Leaks Gallery</title></head>"
        b"<body><h1>Mira Example</h1>"
        b"<a href='https://www.instagram.com/mira.example/'>Instagram</a>"
        b"<a href='https://onlyfans.com/mira.example'>OnlyFans</a>"
        b"</body></html>"
    )

    class _FakeResp(io.BytesIO):
        def __init__(self, data, ctype="text/html; charset=utf-8"):
            super().__init__(data)
            self.status = 200
            self.headers = {"Content-Type": ctype}

        def getcode(self):
            return 200

    def fake_alias_urlopen(req, timeout=6):
        _mark_upstream("alias_page", DELAYS["alias_page"])
        return _FakeResp(leak_html)

    # 4) Delayed Instagram / OG profile fetcher
    ig_fake = FakeFetch(ig_routes())

    def fake_profile_urlopen(req, timeout=6):
        _mark_upstream("profile", DELAYS["profile"])
        return ig_fake(req, timeout=timeout)

    # 5) Delayed thumbnail opener (used by api_thumb and thumb_sheet)
    class FakeThumbOpener:
        def open(self, req, timeout=8):
            _mark_upstream("thumb", DELAYS["thumb"])
            u = req.full_url if hasattr(req, "full_url") else str(req)
            idx = int(hashlib.md5(u.encode()).hexdigest(), 16) % len(thumb_bytes)
            return _FakeResp(thumb_bytes[idx], ctype="image/webp")

    # Wire up stubs on the real app modules
    cse_scanner.CSE_ENDPOINT = up_base + "/customsearch/v1"
    chat_proxy.DEEPSEEK_URL = up_base + "/chat/completions"
    leakshaven.BASE = lsv_base
    leakshaven.ENABLED = True
    leakshaven.MIN_GAP = 0.0
    leakshaven.CACHE_TTL = 0
    alias_enrich.urlopen = fake_alias_urlopen
    profile_extract.urlopen = fake_profile_urlopen
    public_app._THUMB_OPENER = FakeThumbOpener()
    public_app.PROFILE_ENABLED = True
    public_app.ALIAS_ENRICH = True
    public_app.SCAN_REUSE_TTL = 0
    media_gather.MEDIA_ENABLED = False
    public_app.SCAN_LIMITER = ratelimit.Limiter(rate_per_min=10**6, burst=10**6, max_concurrent=100)
    public_app.RESULT_LIMITER = ratelimit.Limiter(rate_per_min=10**6, burst=10**6, max_concurrent=100)
    public_app.THUMB_LIMITER = ratelimit.Limiter(rate_per_min=10**6, burst=10**6, max_concurrent=1000)
    thumb_sheet.LIMITER = ratelimit.Limiter(rate_per_min=10**6, burst=10**6, max_concurrent=1000)

    db.DB_PATH = os.environ["PUBLIC_DB"]
    db.init_db()

    # Instrument wc.sse, api_public_scan, api_scan_result without editing app/
    orig_sse = wc.sse

    def wrapped_sse(h, event, data):
        now = time.perf_counter()
        if event in ("partial", "result"):
            with lock:
                rec = state["scan"]
                if rec is not None:
                    if rec["t_first_partial_sse"] is None:
                        rec["t_first_partial_sse"] = now
                    if event == "result":
                        rec["t_result_sse"] = now
                        try:
                            state["last_payload"] = json.loads(data)
                        except Exception:
                            pass
        return orig_sse(h, event, data)

    wc.sse = wrapped_sse

    orig_public_scan = public_app.Handler.api_public_scan
    orig_scan_result = public_app.Handler.api_scan_result
    orig_do_get = public_app.Handler.do_GET
    orig_do_post = public_app.Handler.do_POST

    def bench_public_scan(self):
        with lock:
            state["scan"] = _new_scan_rec()
        try:
            return orig_public_scan(self)
        finally:
            with lock:
                if state["scan"] is not None:
                    state["scan"]["t_req_end"] = time.perf_counter()

    def bench_scan_result(self, slug):
        t0 = time.perf_counter()
        try:
            return orig_scan_result(self, slug)
        finally:
            t1 = time.perf_counter()
            with lock:
                state["result_get"] = {"slug": slug, "server_ms": (t1 - t0) * 1000.0}

    def bench_do_get(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/js/analytics.js":
            src = (ROOT / "site" / "js" / "analytics.js").read_text(encoding="utf-8")
            body = re.sub(r"const (ADS_ID|LABEL_SCAN|LABEL_CONTACT) = '[^']*'", r"const \1 = ''", src).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/__bench/last":
            with lock:
                rec = state["scan"]
                scan_out = None
                if rec is not None:
                    t_start = rec["t_req_start"]
                    t_u0 = rec["t_first_upstream"] or rec["t_result_sse"] or rec["t_req_end"] or t_start
                    t_u1 = rec["t_last_upstream_end"] or t_u0
                    t_res = rec["t_result_sse"] or rec["t_req_end"] or t_u1
                    t_part = rec["t_first_partial_sse"] or t_res
                    server_before = (t_u0 - t_start) * 1000.0
                    upstream_wall = (t_u1 - t_u0) * 1000.0
                    fake_wall = union_ms(rec["fake_sleeps"], t_u0, t_u1)
                    server_between = max(0.0, upstream_wall - fake_wall)
                    server_after = max(0.0, (t_res - t_u1) * 1000.0)
                    scan_out = {
                        "server_before_ms": round(server_before, 2),
                        "upstream_wall_ms": round(upstream_wall, 2),
                        "fake_delay_wall_ms": round(fake_wall, 2),
                        "server_between_ms": round(server_between, 2),
                        "server_after_ms": round(server_after, 2),
                        "server_own_ms": round(server_before + server_between + server_after, 2),
                        "server_to_first_sse_ms": round((t_part - t_start) * 1000.0, 2),
                        "server_total_ms": round((t_res - t_start) * 1000.0, 2),
                        "calls": dict(rec["calls"]),
                    }
                out = {
                    "scan": scan_out,
                    "result_get": state["result_get"],
                    "payload": state["last_payload"],
                }
            return self._json(out, 200)
        return orig_do_get(self)

    def bench_do_post(self):
        if self.path == "/__bench/reset":
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n:
                self.rfile.read(n)
            with lock:
                state["scan"] = None
                state["result_get"] = None
            return self._json({"ok": True}, 200)
        return orig_do_post(self)

    public_app.Handler.api_public_scan = bench_public_scan
    public_app.Handler.api_scan_result = bench_scan_result
    public_app.Handler.do_GET = bench_do_get
    public_app.Handler.do_POST = bench_do_post

    srv = ThreadingHTTPServer(("127.0.0.1", port), public_app.Handler)
    srv.daemon_threads = True
    print("ready", flush=True)
    srv.serve_forever()


# ---------------------------------------------------------------------------
# Client-side timing hook injected via Playwright add_init_script
# ---------------------------------------------------------------------------
CLIENT_INIT_JS = r"""
(() => {
  const B = window.__BENCH = {
    clickAt: null,
    fetchStart: null,
    sseFirstResult: null,
    sseResult: null,
    resultFetchStart: null,
    resultFetchEnd: null,
  };
  document.addEventListener('submit', e => {
    if (e.target && e.target.id === 'scan') B.clickAt = performance.now();
  }, true);
  const origFetch = window.fetch;
  window.fetch = function(input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.indexOf('/api/public-scan') >= 0) {
      B.fetchStart = performance.now();
      return origFetch.apply(this, arguments).then(res => {
        if (!res.body || !res.body.getReader) return res;
        const origGetReader = res.body.getReader.bind(res.body);
        res.body.getReader = function() {
          const reader = origGetReader();
          const origRead = reader.read.bind(reader);
          const dec = new TextDecoder();
          let buf = '';
          reader.read = function() {
            return origRead().then(chunk => {
              if (!chunk.done && chunk.value) {
                buf += dec.decode(chunk.value, { stream: true });
                const now = performance.now();
                if (B.sseFirstResult === null && (buf.indexOf('event: partial') >= 0 || buf.indexOf('event: result') >= 0)) {
                  B.sseFirstResult = now;
                }
                if (B.sseResult === null && buf.indexOf('event: result') >= 0) {
                  B.sseResult = now;
                }
              }
              return chunk;
            });
          };
          return reader;
        };
        return res;
      });
    }
    if (url.indexOf('/api/scan-result/') >= 0 && B.resultFetchStart === null) {
      B.resultFetchStart = performance.now();
      return origFetch.apply(this, arguments).then(res => {
        const origJson = res.json.bind(res);
        res.json = function() {
          return origJson().then(j => {
            if (B.resultFetchEnd === null) B.resultFetchEnd = performance.now();
            return j;
          });
        };
        return res;
      });
    }
    return origFetch.apply(this, arguments);
  };
})();
"""


def _summary(vals):
    if not vals:
        return {"median": 0.0, "worst": 0.0, "runs": []}
    return {
        "median": round(statistics.median(vals), 1),
        "worst": round(max(vals), 1),
        "runs": [round(v, 1) for v in vals],
    }


def _normalize_payload(p):
    """Strip non-deterministic fields (slug, as_of) for golden JSON diffing."""
    if not isinstance(p, dict):
        return p
    out = dict(p)
    out.pop("slug", None)
    out.pop("as_of", None)
    return out


def run_benchmark(runs, out_dir=None, json_path=None, save_golden=None, check_golden=None):
    from playwright.sync_api import sync_playwright

    prev_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    tmp = tempfile.TemporaryDirectory(prefix="bench-scan-")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    err_path = os.path.join(tmp.name, "server.err")
    err_fh = open(err_path, "w")
    proc = subprocess.Popen(
        [sys.executable, str(pathlib.Path(__file__).resolve()), "--serve", "--port", str(port), "--data", tmp.name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=err_fh,
    )
    ready = proc.stdout.readline().decode().strip()
    if ready != "ready":
        err_fh.close()
        err_txt = pathlib.Path(err_path).read_text()
        proc.terminate()
        raise RuntimeError(f"bench server failed to start ({ready!r}):\n{err_txt}")

    t_bench_start = time.perf_counter()
    results = {
        "delays_ms": {k: int(v * 1000) for k, v in DELAYS.items()},
        "runs": runs,
        "viewports": {},
    }
    captured_payload = None
    captured_calls = None
    non_loopback = []

    def _guard_page(pg):
        def _on_req(req):
            u = urllib.parse.urlparse(req.url)
            if u.scheme in ("http", "https") and (u.hostname or "").lower() != "127.0.0.1":
                non_loopback.append(req.url)
        pg.on("request", _on_req)

    launch_args = ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"]
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True, args=launch_args)
            except Exception:
                browser = pw.chromium.launch(headless=True, channel="chrome", args=launch_args)
            for vp_name, vp_size, throttle in VIEWPORTS:
                live_runs = []
                stored_runs = []
                for run_idx in range(runs):
                    urllib.request.urlopen(
                        urllib.request.Request(f"{base}/__bench/reset", data=b"", method="POST")
                    ).read()

                    ctx = browser.new_context(viewport=vp_size)
                    ctx.add_init_script(CLIENT_INIT_JS)
                    page = ctx.new_page()
                    _guard_page(page)
                    cdp = ctx.new_cdp_session(page)
                    if throttle:
                        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
                        cdp.send("Network.enable")
                        cdp.send("Network.emulateNetworkConditions", FAST4G)

                    # ---- Flow A: tap "Scan now" on / ----
                    page.goto(f"{base}/?pip=0", wait_until="load")
                    page.fill("#scan input[name=h]", HANDLE)

                    # Start observer for first real result visible & full report card painted (post-paint rAF->setTimeout(0))
                    page.evaluate("""() => {
                        window.__BENCH_DONE = new Promise((resolve, reject) => {
                            let firstAt = null, fullScheduled = false, settled = false;
                            const finish = (err) => {
                                if (settled) return;
                                settled = true;
                                clearTimeout(timer);
                                obs.disconnect();
                                if (err) reject(err); else resolve();
                            };
                            const timer = setTimeout(() => finish(new Error('bench scan timed out (30s)')), 30000);
                            const check = () => {
                                const card = document.querySelector('.report-card');
                                if (!card) return false;
                                if (card.querySelector('.live-error')) {
                                    finish(new Error('bench scan failed: ' + card.querySelector('.live-error').textContent.trim()));
                                    return true;
                                }
                                const rows = card.querySelectorAll('.live-rows li, .live-partial-hit');
                                if (firstAt === null && rows.length > 0) {
                                    const r = rows[0].getBoundingClientRect();
                                    if (r.height > 0 && r.width > 0) {
                                        firstAt = performance.now();
                                        requestAnimationFrame(() => setTimeout(() => { if (window.__BENCH.firstVisibleAt == null) window.__BENCH.firstVisibleAt = performance.now(); }, 0));
                                    }
                                }
                                const busy = card.getAttribute('aria-busy') === 'true';
                                const done = card.classList.contains('is-live') && !busy &&
                                             (rows.length > 0 || card.querySelector('.live-empty')) &&
                                             card.querySelector('.live-actions');
                                if (done && !fullScheduled) {
                                    fullScheduled = true;
                                    obs.disconnect();
                                    requestAnimationFrame(() => setTimeout(() => {
                                        const fullAt = performance.now();
                                        if (window.__BENCH.firstVisibleAt == null) window.__BENCH.firstVisibleAt = fullAt;
                                        if (window.__BENCH.fullPaintedAt == null) window.__BENCH.fullPaintedAt = fullAt;
                                        finish(null);
                                    }, 0));
                                    return true;
                                }
                                return false;
                            };
                            const obs = new MutationObserver(() => { check(); });
                            obs.observe(document.querySelector('.report-card'), { childList: true, subtree: true, attributes: true });
                            check();
                        });
                    }""")

                    page.click("#scan button[type=submit]")
                    page.evaluate("() => window.__BENCH_DONE")
                    # Let any synchronous post-result handlers settle for 1 frame
                    page.evaluate("() => new Promise(r => requestAnimationFrame(() => r()))")

                    cb = page.evaluate("""() => {
                        const B = window.__BENCH;
                        const rm = performance.getEntriesByName('leakscan:result');
                        const resultMark = rm.length ? rm[rm.length - 1].startTime : B.sseResult;
                        const slug = document.querySelector('.report-card .live')?.getAttribute('data-slug') || '';
                        return {
                            clickAt: B.clickAt,
                            fetchStart: B.fetchStart,
                            sseFirstResult: B.sseFirstResult || resultMark,
                            sseResult: resultMark || B.sseResult,
                            firstVisibleAt: B.firstVisibleAt,
                            fullPaintedAt: B.fullPaintedAt,
                            slug: slug,
                        };
                    }""")

                    srv = json.loads(urllib.request.urlopen(f"{base}/__bench/last").read())
                    sc = srv["scan"]
                    if captured_payload is None and srv.get("payload"):
                        captured_payload = srv["payload"]
                        captured_calls = sc["calls"]

                    client_before = max(0.0, cb["fetchStart"] - cb["clickAt"])
                    client_render_first = max(0.0, cb["firstVisibleAt"] - cb["sseFirstResult"])
                    client_render_full = max(0.0, cb["fullPaintedAt"] - cb["sseResult"])
                    total_first = max(0.0, cb["firstVisibleAt"] - cb["clickAt"])
                    total_full = max(0.0, cb["fullPaintedAt"] - cb["clickAt"])
                    own_code = client_before + sc["server_own_ms"] + client_render_full

                    live_runs.append({
                        "client_before_ms": client_before,
                        "server_before_ms": sc["server_before_ms"],
                        "upstream_wall_ms": sc["upstream_wall_ms"],
                        "fake_delay_wall_ms": sc["fake_delay_wall_ms"],
                        "server_between_ms": sc["server_between_ms"],
                        "server_after_ms": sc["server_after_ms"],
                        "server_own_ms": sc["server_own_ms"],
                        "client_render_first_ms": client_render_first,
                        "client_render_ms": client_render_full,
                        "own_code_ms": own_code,
                        "first_visible_ms": total_first,
                        "full_painted_ms": total_full,
                        "calls": sc["calls"],
                    })

                    if out_dir and run_idx == 0:
                        pathlib.Path(out_dir).mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(pathlib.Path(out_dir) / f"bench-{vp_name}-live.png"))

                    slug = cb["slug"]
                    ctx.close()

                    # ---- Flow B: open stored report /scan/?r=<slug> ----
                    ctx2 = browser.new_context(viewport=vp_size)
                    ctx2.add_init_script(CLIENT_INIT_JS)
                    page2 = ctx2.new_page()
                    _guard_page(page2)
                    cdp2 = ctx2.new_cdp_session(page2)
                    if throttle:
                        cdp2.send("Emulation.setCPUThrottlingRate", {"rate": 4})
                        cdp2.send("Network.enable")
                        cdp2.send("Network.emulateNetworkConditions", FAST4G)

                    page2.goto(f"{base}/scan/?r={slug}&pip=0", wait_until="domcontentloaded")
                    page2.wait_for_function(
                        "() => performance.getEntriesByName('leakscan:report').length > 0",
                        timeout=30000,
                    )

                    sb = page2.evaluate("""() => {
                        const B = window.__BENCH;
                        const nav = performance.getEntriesByType('navigation')[0];
                        const rep = performance.getEntriesByName('leakscan:report')[0];
                        const repStart = performance.getEntriesByName('leakscan:report-start')[0];
                        const scripts = performance.getEntriesByType('resource').filter(
                            r => r.initiatorType === 'script' && r.responseEnd <= B.resultFetchStart
                        );
                        const lastScriptEnd = scripts.reduce((m, r) => Math.max(m, r.responseEnd), nav ? nav.responseEnd : 0);
                        return {
                            navToFetch: B.resultFetchStart,
                            lastScriptEnd: lastScriptEnd,
                            fetchStart: B.resultFetchStart,
                            fetchEnd: B.resultFetchEnd,
                            reportStart: repStart ? repStart.startTime : B.resultFetchEnd,
                            paintedAt: rep ? (rep.startTime + rep.duration) : performance.now(),
                            reportMeasure: rep ? rep.duration : 0,
                        };
                    }""")
                    srv2 = json.loads(urllib.request.urlopen(f"{base}/__bench/last").read())
                    rg = srv2["result_get"] or {"server_ms": 0.0}

                    client_before_b = max(0.0, sb["fetchStart"] - sb["lastScriptEnd"])
                    client_render_b = max(0.0, sb["paintedAt"] - sb["fetchEnd"])
                    own_code_b = client_before_b + rg["server_ms"] + client_render_b

                    stored_runs.append({
                        "nav_to_fetch_ms": sb["navToFetch"],
                        "client_before_ms": client_before_b,
                        "server_ms": rg["server_ms"],
                        "client_render_ms": client_render_b,
                        "report_measure_ms": sb["reportMeasure"],
                        "own_code_ms": own_code_b,
                        "total_ms": sb["paintedAt"],
                    })

                    if out_dir and run_idx == 0:
                        page2.screenshot(path=str(pathlib.Path(out_dir) / f"bench-{vp_name}-stored.png"))
                    ctx2.close()

                def agg(rows, keys):
                    return {k: _summary([r[k] for r in rows]) for k in keys}

                results["viewports"][vp_name] = {
                    "live_scan": agg(live_runs, [
                        "client_before_ms", "server_before_ms", "upstream_wall_ms",
                        "fake_delay_wall_ms", "server_between_ms", "server_after_ms",
                        "server_own_ms", "client_render_first_ms", "client_render_ms",
                        "own_code_ms", "first_visible_ms", "full_painted_ms",
                    ]),
                    "stored_report": agg(stored_runs, [
                        "nav_to_fetch_ms", "client_before_ms", "server_ms",
                        "client_render_ms", "report_measure_ms", "own_code_ms", "total_ms",
                    ]),
                    "calls": live_runs[0]["calls"] if live_runs else {},
                }
            browser.close()
        if non_loopback:
            raise RuntimeError(f"bench attempted non-loopback requests: {non_loopback[:5]}")
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        if proc.stdin:
            try:
                proc.stdin.close()
            except Exception:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        err_fh.close()
        tmp.cleanup()

    results["elapsed_s"] = round(time.perf_counter() - t_bench_start, 1)

    if save_golden and captured_payload is not None:
        gp = pathlib.Path(save_golden)
        gp.parent.mkdir(parents=True, exist_ok=True)
        gp.write_text(
            json.dumps({"payload": _normalize_payload(captured_payload), "calls": captured_calls}, indent=2, sort_keys=True)
        )
    if check_golden and captured_payload is not None:
        gold = json.loads(pathlib.Path(check_golden).read_text())
        cur = _normalize_payload(captured_payload)
        if cur != gold["payload"]:
            print("GOLDEN MISMATCH: result JSON differs from golden!", file=sys.stderr)
            sys.exit(2)
        for k, v in captured_calls.items():
            if v > gold["calls"].get(k, 0):
                print(f"CALL COUNT REGRESSION: {k} {v} > {gold['calls'].get(k, 0)}", file=sys.stderr)
                sys.exit(2)
        print("GOLDEN OK: result JSON identical and upstream call counts <= baseline.")

    if json_path:
        jp = pathlib.Path(json_path)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(results, indent=2))

    print_report(results)
    return results


def print_report(res):
    print(f"\n=== Abolita Scan Benchmark ({res['runs']} runs/viewport, elapsed {res['elapsed_s']}s) ===")
    print("Fake upstream delays (ms): " + ", ".join(f"{k}={v}" for k, v in res["delays_ms"].items()))
    for vp, data in res["viewports"].items():
        ls = data["live_scan"]
        sr = data["stored_report"]
        print(f"\n--- {vp.upper()} ({'390x844, 4x CPU + Fast 4G' if vp == 'phone' else '1440x900, unthrottled'}) ---")
        print(f"Upstream calls/scan: {data['calls']}")
        print("Flow A: Live scan on / (ms: median / worst)")
        print(f"  1. client before request  [real code]:  {ls['client_before_ms']['median']:7.1f} / {ls['client_before_ms']['worst']:7.1f}")
        print(f"  2. server before upstream [real code]:  {ls['server_before_ms']['median']:7.1f} / {ls['server_before_ms']['worst']:7.1f}")
        print(f"  3. waiting on upstream    [total wall]: {ls['upstream_wall_ms']['median']:7.1f} / {ls['upstream_wall_ms']['worst']:7.1f}")
        print(f"       - fake delay         [fake wait]:  {ls['fake_delay_wall_ms']['median']:7.1f} / {ls['fake_delay_wall_ms']['worst']:7.1f}")
        print(f"       - server between     [real code]:  {ls['server_between_ms']['median']:7.1f} / {ls['server_between_ms']['worst']:7.1f}")
        print(f"  4. server after upstream  [real code]:  {ls['server_after_ms']['median']:7.1f} / {ls['server_after_ms']['worst']:7.1f}")
        print(f"  5. client render (full)   [real code]:  {ls['client_render_ms']['median']:7.1f} / {ls['client_render_ms']['worst']:7.1f}")
        print(f"  => OWN CODE TOTAL (1+2+3b+4+5):         {ls['own_code_ms']['median']:7.1f} / {ls['own_code_ms']['worst']:7.1f}")
        print(f"  => FIRST VISIBLE RESULT (click->paint): {ls['first_visible_ms']['median']:7.1f} / {ls['first_visible_ms']['worst']:7.1f}")
        print(f"  => FULL REPORT PAINTED  (click->paint): {ls['full_painted_ms']['median']:7.1f} / {ls['full_painted_ms']['worst']:7.1f}")
        print("Flow B: Stored report /scan/?r=<slug> (ms: median / worst)")
        print(f"  1. nav -> fetch start     [net + js]:   {sr['nav_to_fetch_ms']['median']:7.1f} / {sr['nav_to_fetch_ms']['worst']:7.1f}")
        print(f"     (js before request)    [real code]:  {sr['client_before_ms']['median']:7.1f} / {sr['client_before_ms']['worst']:7.1f}")
        print(f"  2. server /api/scan-res   [real code]:  {sr['server_ms']['median']:7.1f} / {sr['server_ms']['worst']:7.1f}")
        print(f"  3. client render          [real code]:  {sr['client_render_ms']['median']:7.1f} / {sr['client_render_ms']['worst']:7.1f}")
        print(f"     (leakscan:report)      [real code]:  {sr['report_measure_ms']['median']:7.1f} / {sr['report_measure_ms']['worst']:7.1f}")
        print(f"  => OWN CODE TOTAL (1b+2+3):             {sr['own_code_ms']['median']:7.1f} / {sr['own_code_ms']['worst']:7.1f}")
        print(f"  => REPORT PAINTED         (nav->paint): {sr['total_ms']['median']:7.1f} / {sr['total_ms']['worst']:7.1f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--data", default="")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--out", default="", help="Optional dir for screenshots")
    ap.add_argument("--json", default="", help="Optional path to write JSON results")
    ap.add_argument("--save-golden", default="", help="Save normalized result JSON + call counts")
    ap.add_argument("--check-golden", default="", help="Verify result JSON + call counts against golden")
    args = ap.parse_args()
    if args.serve:
        run_server(args.port, args.data)
    else:
        run_benchmark(args.runs, out_dir=args.out or None, json_path=args.json or None,
                      save_golden=args.save_golden or None, check_golden=args.check_golden or None)


if __name__ == "__main__":
    main()
