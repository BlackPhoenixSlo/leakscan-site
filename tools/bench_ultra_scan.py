#!/usr/bin/env python3
"""Repeatable end-to-end scan profiler & benchmark for ultra/ (NOC).

Runs the REAL ultra/live_stream_site.py + full pipeline_steps.py subprocesses
on 127.0.0.1 against a deterministic local stub server that imitates all 380
verified hosts in ultra/bruqi_detection_map.json (fast hits, deep sequential
galleries, Angular SSR + JSON API, paginated & pagination-ignoring profiles,
redirects, search echoes, Cloudflare 403/503 blocks, slow/failing/timeout hosts,
and synthetic Google CSE + thumbnails).

Works against unmodified main AND any PR branch via a temp PYTHONPATH
sitecustomize.py that:
  1) Hard-blocks any non-loopback socket connection (zero packets leave 127.0.0.1).
  2) Routes all non-loopback http.client/urllib traffic to the local stub while
     preserving original URLs, hosts, schemes, redirects, and keep-alive reuse.
  3) Logs every subprocess start/end and user+sys CPU seconds to a trace file.

Usage (on jaka, inside suite-slot):
  python3 tools/bench_ultra_scan.py --ultra-dir ultra --out /tmp/noc-base.json
  python3 tools/bench_ultra_scan.py --compare main_dir pr_dir --runs 2
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import pathlib
import random
import re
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
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
HANDLE = "janedoee"
ALT_ALIASES = ("jane.doe", "jdoeex")

# Synthetic skin-toned JPEG (>3.5 KB so build_gallery & build_google_shots accept it)
def _make_synthetic_jpeg(seed: int = 0) -> bytes:
    from PIL import Image
    rng = random.Random(seed)
    im = Image.new("RGB", (180, 220))
    px = []
    for y in range(220):
        for x in range(180):
            # Vary RGB slightly so ahash differs per image while scoring high skin fraction
            r = 210 + ((x + seed * 17) % 30) - (y // 15)
            g = 150 + ((y + seed * 13) % 25) - (x // 20)
            b = 110 + ((x ^ y ^ seed) % 20)
            if (x + seed * 11) % 37 < 4:
                r, g, b = 45 + (seed * 7) % 30, 50, 65
            px.append((max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))))
    im.putdata(px)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    data = buf.getvalue()
    if len(data) < 3500:
        data += b"\x00" * (3600 - len(data))
    return data


_JPEG_CACHE: dict[int, bytes] = {}
_JPEG_LOCK = threading.Lock()


def synthetic_jpeg(key: str) -> bytes:
    idx = int(hashlib.md5(key.encode("utf-8")).hexdigest()[:4], 16) % 32
    with _JPEG_LOCK:
        if idx not in _JPEG_CACHE:
            _JPEG_CACHE[idx] = _make_synthetic_jpeg(idx)
        return _JPEG_CACHE[idx]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# Deterministic host behavior model over ultra/bruqi_detection_map.json
# ---------------------------------------------------------------------------
def build_host_model(dmap_path: pathlib.Path, no_cf503: bool = False):
    dmap = json.load(open(dmap_path, encoding="utf-8"))
    verified = {d: v for d, v in dmap.items() if v.get("verified") and v.get("check_url")}

    # Realistic curated roles across the 380 verified hosts
    # 1) Title-alias listers (8 hosts from title_aliases._HOST_TMPL):
    #    fapello.com, leakgallery.com, nudogram.com, fapeza.com, fapachi.com,
    #    nudostar.tv, fapodrop.com, masterfap.net
    seq_hit_hosts = {
        "fapello.com": {"posts": 12, "delay": 0.05, "grid": True},
        "fapeza.com": {"posts": 10, "delay": 0.06},
        "fapexy.com": {"posts": 8, "delay": 0.06},
        "fapopedia.net": {"posts": 7, "delay": 0.05},
        "nudogram.com": {"posts": 8, "delay": 0.06},
        "thefappening.plus": {"posts": 6, "delay": 0.05},
        "xxxbp.tv": {"posts": 6, "delay": 0.05},
        "wildskirts.com": {"posts": 9, "delay": 0.07},
    }
    # Profile / paginated / redirect / hashed hit hosts
    profile_hit_hosts = {
        "nudostar.tv": {"pages": 3, "delay": 0.05, "mode": "real_page_q"},
        "leakedmodels.com": {"pages": 2, "delay": 0.06, "mode": "real_page_slash"},
        "masterfap.net": {"pages": 1, "delay": 0.05, "mode": "ignore_page_q", "redirect_profile": True},
        "fapachi.com": {"pages": 1, "delay": 0.06, "mode": "ignore_page_q"},
        "onlytreon.com": {"pages": 1, "delay": 0.08, "mode": "redirect_page_q"},
        "prothots.com": {"pages": 1, "delay": 0.05, "mode": "ignore_page_q"},
        "thothd.com": {"pages": 2, "delay": 0.06, "mode": "hashed"},
        "picazor.com": {"pages": 1, "delay": 0.05, "mode": "ignore_page_q"},
        "erothots.co": {"pages": 1, "delay": 0.05, "mode": "search_hit"},
        "fapelloleaks.com": {"pages": 1, "delay": 0.05, "mode": "search_hit"},
    }
    # Blocked / flaky hosts (incl. 1 title_aliases lister + 1 empty MAJOR_SITE)
    cf_503_hosts = set() if no_cf503 else {"fapodrop.com", "hotleaks.tv"}
    cf_403_hosts = {"gotanynudes.com", "fapfappy.com"}
    echo_hosts = {"xxbrits.com", "thotbook.tv"}

    # Assign remaining non-special verified domains deterministically
    special = (
        {"leakgallery.com"}
        | set(seq_hit_hosts)
        | set(profile_hit_hosts)
        | cf_503_hosts
        | cf_403_hosts
        | echo_hosts
    )
    extra_profile_hits = set()
    extra_search_hits = set()
    hanging_hosts = set()
    reset_hosts = set()
    slow_404_hosts = set()
    redirect_404_hosts = set()

    rest = sorted(d for d in verified if d not in special)
    for idx, d in enumerate(rest):
        m = verified[d].get("method")
        if len(extra_profile_hits) < 4 and m == "profile" and not verified[d].get("content_url"):
            extra_profile_hits.add(d)
            profile_hit_hosts[d] = {
                "pages": 1 if idx % 2 == 0 else 2,
                "delay": 0.06,
                "mode": "ignore_page_q" if idx % 2 == 0 else "real_page_q",
            }
        elif len(extra_search_hits) < 3 and m == "search" and not verified[d].get("content_url"):
            extra_search_hits.add(d)
            profile_hit_hosts[d] = {"pages": 1, "delay": 0.06, "mode": "search_hit"}
        elif len(echo_hosts) < 10 and m == "search":
            echo_hosts.add(d)
        elif len(hanging_hosts) < 3:
            hanging_hosts.add(d)
        elif len(reset_hosts) < 5:
            reset_hosts.add(d)
        elif len(cf_403_hosts) < 12:
            cf_403_hosts.add(d)
        elif len(redirect_404_hosts) < 12:
            redirect_404_hosts.add(d)
        elif len(slow_404_hosts) < 20:
            slow_404_hosts.add(d)

    return {
        "verified": verified,
        "seq_hits": seq_hit_hosts,
        "profile_hits": profile_hit_hosts,
        "cf_503": cf_503_hosts,
        "cf_403": cf_403_hosts,
        "echo": echo_hosts,
        "hanging": hanging_hosts,
        "reset": reset_hosts,
        "slow_404": slow_404_hosts,
        "redirect_404": redirect_404_hosts,
    }


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


KNOWN_SLUGS_NORM = {_norm(HANDLE)} | {_norm(a) for a in ALT_ALIASES}


def _extract_matching_slug(path_and_q: str) -> str | None:
    low = urllib.parse.unquote(path_and_q).lower()
    for a in (HANDLE, *ALT_ALIASES, "jane-doe"):
        if a in low:
            return a
    n = _norm(low)
    for k in KNOWN_SLUGS_NORM:
        if k and k in n:
            return HANDLE
    return None


def _is_exact_known_slug(seg: str) -> bool:
    s = urllib.parse.unquote(seg or "").strip().lower()
    return s in {HANDLE, *ALT_ALIASES, "jane-doe", "janedoe"}


# ---------------------------------------------------------------------------
# Local HTTP/1.1 Keep-Alive Stub Server
# ---------------------------------------------------------------------------
class StubServer:
    def __init__(self, dmap_path: pathlib.Path, new_conn_delay: float = 0.035, no_cf503: bool = False):
        self.model = build_host_model(dmap_path, no_cf503=no_cf503)
        self.new_conn_delay = new_conn_delay
        self.stop_event = threading.Event()
        self.log_lock = threading.Lock()
        self.requests: list[dict] = []
        self.port = free_port()
        self._server = self._build_server()
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self.stop_event.set()
        self._server.shutdown()
        self._server.server_close()

    def _sleep(self, seconds: float) -> bool:
        if seconds <= 0:
            return True
        return not self.stop_event.wait(seconds)

    def _record(self, entry: dict):
        with self.log_lock:
            self.requests.append(entry)

    def _build_server(self):
        stub = self

        class ReuseThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def handle(self):
                self._req_count = 0
                super().handle()

            def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8", extra: dict | None = None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                conn = (self.headers.get("Connection") or "").lower()
                if conn == "close":
                    self.send_header("Connection", "close")
                    self.close_connection = True
                else:
                    self.send_header("Connection", "keep-alive")
                    self.close_connection = False
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                t0 = time.monotonic()
                self._req_count += 1
                conn_reused = self._req_count > 1
                orig_host = (self.headers.get("X-Stub-Host") or self.headers.get("Host") or "").split(":")[0].lower()
                orig_scheme = (self.headers.get("X-Stub-Scheme") or "https").lower()
                step = self.headers.get("X-Stub-Step") or "unknown"
                pid = int(self.headers.get("X-Stub-Pid") or "0")
                path_q = self.path
                orig_url = f"{orig_scheme}://{orig_host}{path_q}"

                # Simulated TLS + TCP handshake overhead on brand-new connections only
                if not conn_reused and stub.new_conn_delay > 0:
                    if not stub._sleep(stub.new_conn_delay):
                        return

                code, ctype, body, extra = stub._dispatch(orig_host, orig_scheme, path_q)
                if code == -1:
                    # Simulate abrupt connection reset
                    self.close_connection = True
                    t1 = time.monotonic()
                    stub._record({
                        "t0": t0, "t1": t1, "wait": round(t1 - t0, 4),
                        "step": step, "pid": pid, "host": orig_host, "url": orig_url,
                        "status": 0, "bytes": 0, "reused": conn_reused,
                    })
                    try:
                        self.connection.close()
                    except OSError:
                        pass
                    return

                t1 = time.monotonic()
                stub._record({
                    "t0": t0, "t1": t1, "wait": round(t1 - t0, 4),
                    "step": step, "pid": pid, "host": orig_host, "url": orig_url,
                    "status": code, "bytes": len(body), "reused": conn_reused,
                })
                try:
                    self._send(code, body, ctype=ctype, extra=extra)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True

        return ReuseThreadingHTTPServer(("127.0.0.1", self.port), Handler)

    def _cse_response(self, path_q: str):
        self._sleep(0.10)
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path_q).query)
        q = (qs.get("q") or [""])[0]
        stype = (qs.get("searchType") or [""])[0]
        excl = set(re.findall(r"-site:([a-z0-9.-]+)", q.lower()))

        if stype == "image":
            pool = [
                ("fapello.com", f"https://fapello.com/{HANDLE}/1/", f"{HANDLE} leaked photo 1"),
                ("leakgallery.com", f"https://leakgallery.com/{HANDLE}/101", f"{HANDLE} gallery 101"),
                ("fapeza.com", f"https://fapeza.com/{HANDLE}/1/", f"{HANDLE} nude set"),
                ("nudostar.tv", f"https://nudostar.tv/models/{HANDLE}/", f"{HANDLE} nudostar"),
                ("nudogram.com", f"https://nudogram.com/models/{HANDLE}/1/", f"{HANDLE} nudogram"),
                ("fapexy.com", f"https://fapexy.com/{HANDLE}/1/", f"{HANDLE} fapexy"),
                ("wildskirts.com", f"https://wildskirts.com/{HANDLE}/1", f"{HANDLE} wildskirts"),
                ("thothd.com", f"https://thothd.com/tags/{HANDLE}/", f"{HANDLE} thothd"),
                ("masterfap.net", f"https://masterfap.net/{HANDLE}/", f"{HANDLE} masterfap"),
                ("fapopedia.net", f"https://fapopedia.net/{HANDLE}/1/", f"{HANDLE} fapopedia"),
                ("leakedmodels.com", f"https://leakedmodels.com/{HANDLE}/", f"{HANDLE} leakedmodels"),
                ("onlytreon.com", f"https://onlytreon.com/{HANDLE}/", f"{HANDLE} onlytreon"),
                ("prothots.com", f"https://prothots.com/{HANDLE}/", f"{HANDLE} prothots"),
                ("fapachi.com", f"https://fapachi.com/{HANDLE}/", f"{HANDLE} fapachi"),
            ]
            items = []
            for idx, (dom, ctx, title) in enumerate(pool):
                if dom in excl:
                    continue
                items.append({
                    "title": title,
                    "link": f"https://{dom}/media/{HANDLE}-{idx+1}.jpg",
                    "image": {
                        "thumbnailLink": f"https://encrypted-tbn0.gstatic.com/images?q=tbn:STUB{idx:03d}_{dom}",
                        "contextLink": ctx,
                    },
                })
                if len(items) >= 4:
                    break
            return 200, "application/json", json.dumps({"items": items}).encode(), None

        web_pool = [
            ("fapello.com", f"https://fapello.com/{HANDLE}/", f"{HANDLE} Nude Leaks - Fapello"),
            ("leakgallery.com", f"https://leakgallery.com/{HANDLE}/101", f"{HANDLE} Leaks - LeakGallery"),
            ("fapeza.com", f"https://fapeza.com/{HANDLE}/", f"{HANDLE} OnlyFans Leaks - Fapeza"),
            ("nudostar.tv", f"https://nudostar.tv/models/{HANDLE}/", f"{HANDLE} Gallery - NudoStar"),
            ("nudogram.com", f"https://nudogram.com/models/{HANDLE}/", f"{HANDLE} Photos - Nudogram"),
            ("fapexy.com", f"https://fapexy.com/{HANDLE}/", f"{HANDLE} Leaks - Fapexy"),
            ("wildskirts.com", f"https://wildskirts.com/{HANDLE}/", f"{HANDLE} Set - Wildskirts"),
            ("fapopedia.net", f"https://fapopedia.net/{HANDLE}/", f"{HANDLE} Album - Fapopedia"),
            ("masterfap.net", f"https://masterfap.net/{HANDLE}/", f"{HANDLE} Pics - MasterFap"),
            ("leakedmodels.com", f"https://leakedmodels.com/{HANDLE}/", f"{HANDLE} Models - LeakedModels"),
            ("thefappening.plus", f"https://thefappening.plus/{HANDLE}/", f"{HANDLE} - TheFappening"),
            ("onlytreon.com", f"https://onlytreon.com/{HANDLE}/", f"{HANDLE} - OnlyTreon"),
            ("prothots.com", f"https://prothots.com/{HANDLE}/", f"{HANDLE} - ProThots"),
            ("fapachi.com", f"https://fapachi.com/{HANDLE}/", f"{HANDLE} - Fapachi"),
            ("xxxbp.tv", f"https://xxxbp.tv/x/{HANDLE}/", f"{HANDLE} - XXXBP"),
            ("thothd.com", f"https://thothd.com/tags/{HANDLE}/", f"{HANDLE} - ThotHD"),
            ("erothots.co", f"https://erothots.co/videos/{HANDLE}-clip-1", f"{HANDLE} - Erothots"),
            ("fapelloleaks.com", f"https://fapelloleaks.com/{HANDLE}/", f"{HANDLE} - FapelloLeaks"),
            ("xxbrits.com", f"https://xxbrits.com/search/{HANDLE}/", f"{HANDLE} Search - XXBrits"),
        ]
        items = []
        for idx, (dom, link, title) in enumerate(web_pool):
            if dom in excl:
                continue
            items.append({
                "title": title,
                "link": link,
                "snippet": f"{HANDLE} leaked content on {dom}.",
                "pagemap": {
                    "cse_thumbnail": [{"src": f"https://encrypted-tbn0.gstatic.com/images?q=tbn:WEB{idx:03d}_{dom}"}]
                },
            })
            if len(items) >= 3:
                break
        payload = {"searchInformation": {"totalResults": "4280"}, "items": items}
        return 200, "application/json", json.dumps(payload).encode(), None

    def _dispatch(self, host: str, scheme: str, path_q: str):
        base = host[4:] if host.startswith("www.") else host
        sp = urllib.parse.urlsplit(path_q)
        path = sp.path
        query = sp.query
        segs = [s for s in path.split("/") if s]

        # 1) Google CSE API + gstatic thumbnails + favicons
        if base == "googleapis.com" and path.startswith("/customsearch/v1"):
            return self._cse_response(path_q)
        if base == "gstatic.com" or host == "encrypted-tbn0.gstatic.com":
            self._sleep(0.04)
            return 200, "image/jpeg", synthetic_jpeg(path_q), None
        if base == "google.com" and path.startswith("/s2/favicons"):
            self._sleep(0.05)
            return 200, "image/jpeg", synthetic_jpeg("fav:" + query), None

        # 2) Direct media images (for build_gallery & build_google_shots)
        if re.search(r"\.(jpe?g|png|webp)(\?|$)", path, re.I):
            self._sleep(0.04)
            return 200, "image/jpeg", synthetic_jpeg(host + path), None

        # 3) leakgallery.com special Angular SSR + JSON API
        if base == "leakgallery.com":
            if host == "api.leakgallery.com":
                self._sleep(0.05)
                # /profile/{slug} or /profile/{slug}/{page}
                if len(segs) >= 2 and segs[0] == "profile":
                    slug = urllib.parse.unquote(segs[1]).lower()
                    page = int(segs[2]) if len(segs) >= 3 and segs[2].isdigit() else 1
                    if slug not in {HANDLE, "jane.doe"}:
                        return 404, "application/json", b'{"medias":[]}', None
                    if page > 3:
                        return 200, "application/json", json.dumps({"mediaCount": 18, "medias": []}).encode(), None
                    medias = [
                        {
                            "id": (page - 1) * 6 + i + 100,
                            "file_path": f"content/{slug}/{slug}-img-{(page - 1) * 6 + i + 1}.jpg",
                        }
                        for i in range(6)
                    ]
                    resp = {
                        "mediaCount": 18,
                        "profile": {"username": slug, "old_usernames": "jane.doe" if slug == HANDLE else ""},
                        "medias": medias,
                    }
                    return 200, "application/json", json.dumps(resp).encode(), None
                return 404, "application/json", b"{}", None

            self._sleep(0.05)
            if segs and segs[0] == "search" and len(segs) >= 2:
                qslug = urllib.parse.unquote(segs[1]).lower()
                if _is_exact_known_slug(qslug):
                    ng = json.dumps({"models": [{"username": HANDLE}, {"username": "jane.doe"}]})
                    html = (
                        f"<html><head><title>{HANDLE} / jane.doe / jdoeex Nude Leaks OnlyFans - LeakGallery</title></head>"
                        f"<body><a href='https://leakgallery.com/{HANDLE}/100'>{HANDLE}</a>"
                        f"<script id='ng-state'>{ng}</script>" + (" " * 400) + "</body></html>"
                    )
                    return 200, "text/html; charset=utf-8", html.encode(), None
                return 404, "text/html; charset=utf-8", b"<html><title>Not found</title></html>", None
            if segs and _is_exact_known_slug(segs[0]):
                html = (
                    f"<html><head><title>{HANDLE} / jane.doe / jdoeex Nude Leaks OnlyFans - LeakGallery</title></head>"
                    f"<body><h1>{HANDLE}</h1>" + (" " * 400) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None
            return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

        # 4) Hanging / reset / CF-blocked / slow-404 / redirect-404 hosts
        if base in self.model["hanging"]:
            self._sleep(22.0)  # longer than both scan (15s) and crawl (8s) timeouts
            return 504, "text/plain", b"gateway timeout", None

        if base in self.model["reset"]:
            self._sleep(0.25)
            return -1, "text/plain", b"", None

        if base in self.model["cf_503"]:
            self._sleep(0.18)
            cf = b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
            return 503, "text/html; charset=utf-8", cf, None

        if base in self.model["cf_403"]:
            self._sleep(0.15)
            cf = b"<html><head><title>Attention Required! | Cloudflare</title></head><body>Access denied</body></html>"
            return 403, "text/html; charset=utf-8", cf, None

        if base in self.model["redirect_404"]:
            self._sleep(0.08)
            if path != "/not-found":
                return 302, "text/plain", b"", {"Location": f"{scheme}://{host}/not-found"}
            return 404, "text/html; charset=utf-8", b"<html><title>Not found</title></html>", None

        if base in self.model["slow_404"]:
            self._sleep(0.45)
            return 404, "text/html; charset=utf-8", b"<html><title>Not found</title></html>", None

        # 5) Search-echo-only hosts (200 OK echoing handle, 0 real target tiles)
        if base in self.model["echo"]:
            self._sleep(0.06)
            slug = _extract_matching_slug(path_q)
            if not slug:
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            padding = "".join(
                f"<a href='https://{host}/video/{5000+i}/other-model-{i}' title='Other Model {i}'>Other Model {i}</a>"
                for i in range(8)
            )
            html = (
                f"<html><head><title>Search results for {slug} - {base}</title></head>"
                f"<body><input value='{slug}'><div class='grid'>{padding}</div>"
                + (" " * 350) + "</body></html>"
            )
            return 200, "text/html; charset=utf-8", html.encode(), None

        # 6) Sequential gallery hit hosts (fapello, fapeza, fapexy, nudogram, ...)
        if base in self.model["seq_hits"]:
            cfg = self.model["seq_hits"][base]
            self._sleep(cfg["delay"])
            # fapello lazy-load grid: /ajax/model/{name}/page-{idx}/
            if cfg.get("grid") and path.startswith("/ajax/model/"):
                m = re.match(r"^/ajax/model/([^/]+)/page-(\d+)/?$", path)
                if not m or not _is_exact_known_slug(m.group(1)):
                    return 404, "text/html; charset=utf-8", b"", None
                slug, pg = m.group(1).lower(), int(m.group(2))
                per_page = 6
                start = (pg - 1) * per_page + 1
                if start > cfg["posts"]:
                    return 200, "text/html; charset=utf-8", b"", None
                end = min(cfg["posts"], start + per_page - 1)
                links = "".join(f"<a href='https://{host}/{slug}/{i}/'>post {i}</a>" for i in range(start, end + 1))
                return 200, "text/html; charset=utf-8", f"<div>{links}</div>".encode(), None

            # Search page
            if "/search/" in path:
                qseg = segs[-1] if segs else ""
                if not _is_exact_known_slug(qseg):
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                prof = f"https://{host}/models/{HANDLE}/" if base == "nudogram.com" else f"https://{host}/{HANDLE}/"
                html = (
                    f"<html><head><title>{HANDLE} / jane.doe / jdoeex Nude Leaks OnlyFans - {base}</title></head>"
                    f"<body><a href='{prof}' title='{HANDLE} gallery'>{HANDLE} leaks</a>"
                    f"<img src='https://{host}/media/{HANDLE}-thumb.jpg'>" + (" " * 350) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None

            # Numbered post page: /{slug}/{idx}/ or /models/{slug}/{idx}/ or /x/{slug}/{idx}
            if segs and segs[-1].isdigit() and len(segs) >= 2 and segs[-2] != "page":
                idx = int(segs[-1])
                slug = segs[-2].lower()
                if not _is_exact_known_slug(slug) or idx < 1 or idx > cfg["posts"]:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                imgs = "".join(
                    f"<img src='https://{host}/content/{slug}/{slug}-post-{idx}-{k}.jpg'>"
                    for k in (1, 2)
                )
                html = (
                    f"<html><head><title>{slug} photo {idx} - {base}</title></head>"
                    f"<body>{imgs}" + (" " * 350) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None

            # Pagination on profile
            if "/page/" in path:
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

            # Profile page
            slug_cand = segs[-1].lower() if segs else ""
            if not _is_exact_known_slug(slug_cand):
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            title_aliases = f"{HANDLE} / jane.doe / jdoeex Nude Leaks OnlyFans - {base}"
            imgs = "".join(f"<img src='https://{host}/content/{slug_cand}/{slug_cand}-grid-{k}.jpg'>" for k in range(1, 5))
            html = (
                f"<html><head><title>{title_aliases}</title></head>"
                f"<body><h1>{slug_cand}</h1>{imgs}" + (" " * 350) + "</body></html>"
            )
            return 200, "text/html; charset=utf-8", html.encode(), None

        # 7) Profile / paginated / redirect / hashed / search-hit hosts
        if base in self.model["profile_hits"]:
            cfg = self.model["profile_hits"][base]
            self._sleep(cfg["delay"])
            mode = cfg["mode"]

            # masterfap redirect from /profile/{slug}/ -> /{slug}/
            if cfg.get("redirect_profile") and path.startswith("/profile/") and len(segs) >= 2:
                slug_cand = segs[1].lower()
                if _is_exact_known_slug(slug_cand):
                    return 301, "text/plain", b"", {"Location": f"{scheme}://{host}/{slug_cand}/"}
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

            # Extract slug candidate from path (ignoring /page/N suffix)
            clean_segs = segs[:-2] if (len(segs) >= 2 and segs[-2] == "page" and segs[-1].isdigit()) else segs
            page_slash = int(segs[-1]) if (len(segs) >= 2 and segs[-2] == "page" and segs[-1].isdigit()) else None
            qs = urllib.parse.parse_qs(query)
            page_q = int(qs["page"][0]) if ("page" in qs and qs["page"][0].isdigit()) else None

            slug_cand = ""
            for s in reversed(clean_segs):
                if s.lower() not in ("models", "model", "tags", "tag", "search", "x", "profile"):
                    slug_cand = s.lower()
                    break
            if not _is_exact_known_slug(slug_cand):
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

            # Handle pagination modes faithfully
            if mode == "redirect_page_q" and page_q is not None:
                return 301, "text/plain", b"", {"Location": f"{scheme}://{host}/{slug_cand}/"}
            if mode == "redirect_page_q" and page_slash is not None:
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            if mode == "ignore_page_q" and page_slash is not None:
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            if mode == "real_page_q":
                if page_slash is not None:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                pg = page_q or 1
                if pg > cfg["pages"]:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            elif mode == "real_page_slash":
                if page_q is not None:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                pg = page_slash or 1
                if pg > cfg["pages"]:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            elif mode == "hashed":
                if page_slash is not None:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                pg = page_q or 1
                if pg > cfg["pages"]:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            else:
                pg = 1

            if mode == "hashed":
                imgs = "".join(
                    f"<img src='https://cdn.{base}/h/{hashlib.md5(f'{base}:{slug_cand}:{pg}:{k}'.encode()).hexdigest()[:12]}.jpg'>"
                    for k in range(1, 6)
                )
            else:
                imgs = "".join(
                    f"<img src='https://{host}/img/{slug_cand}/{slug_cand}-p{pg}-{k}.jpg'>"
                    for k in range(1, 6)
                )
            detail_links = "".join(
                f"<a href='https://{host}/gallery/{slug_cand}/{pg * 100 + k}' title='{slug_cand} gallery {pg}-{k}'>{slug_cand} set {k}</a>"
                for k in range(1, 3)
            )
            if base in ("nudostar.tv", "fapachi.com"):
                title = f"{HANDLE} / jane.doe / jdoeex Nude Leaks OnlyFans - {base}"
            else:
                title = f"{slug_cand} Free OnlyFans Nude Leaked Pictures | {base}"
            html = (
                f"<html><head><title>{title}</title></head>"
                f"<body><h1>{slug_cand}</h1>{detail_links}{imgs}" + (" " * 350) + "</body></html>"
            )
            return 200, "text/html; charset=utf-8", html.encode(), None

        # 8) Default: fast empty / 404 host
        hval = int(hashlib.md5(base.encode()).hexdigest()[:4], 16)
        self._sleep(0.03 + (hval % 60) / 1000.0)
        return 404, "text/html; charset=utf-8", b"<html><title>Not found</title></html>", None


# ---------------------------------------------------------------------------
# sitecustomize.py shim injected via PYTHONPATH
# ---------------------------------------------------------------------------
SITECUSTOMIZE_SRC = r'''
import atexit
import http.client
import json
import os
import resource
import socket
import sys
import time

_STUB_PORT = int(os.environ.get("ULTRA_STUB_PORT") or "0")
_TRACE_FILE = os.environ.get("ULTRA_TRACE_FILE") or ""
_T0 = time.monotonic()
_STEP = os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else "python"

if _STUB_PORT:
    # Force stdlib path when requested so curl_cffi (if installed) doesn't bypass http.client
    if os.environ.get("ULTRA_STUB_FORCE_STDLIB", "1") == "1":
        sys.modules["curl_cffi"] = None

    # 1) Hard non-loopback socket guard
    _ORIG_CONNECT = socket.socket.connect

    def _guarded_connect(self, address):
        if isinstance(address, tuple) and address:
            host = str(address[0])
            if host not in ("127.0.0.1", "::1", "localhost"):
                raise OSError(f"ULTRA_STUB blocked non-loopback connect to {host!r}")
        return _ORIG_CONNECT(self, address)

    socket.socket.connect = _guarded_connect

    # 2) Route non-loopback http.client connections to local stub (preserves keep-alive & URLs)
    _OrigHTTP = http.client.HTTPConnection
    _OrigHTTPS = http.client.HTTPSConnection

    def _is_loopback(host):
        h = (host or "").split(":")[0].lower().strip("[]")
        return h in ("127.0.0.1", "::1", "localhost")

    def _make_stub_conn(orig_cls, scheme):
        class _StubConn(_OrigHTTP):
            def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs):
                self._stub_bypass = _is_loopback(host)
                self._stub_host = host
                self._stub_scheme = scheme
                if self._stub_bypass:
                    orig_cls.__init__(self, host, port=port, timeout=timeout, **kwargs)
                else:
                    _OrigHTTP.__init__(self, "127.0.0.1", _STUB_PORT, timeout=timeout)

            def connect(self):
                if self._stub_bypass:
                    return orig_cls.connect(self)
                return _OrigHTTP.connect(self)

            def putrequest(self, method, url, skip_host=False, skip_accept_encoding=False):
                if self._stub_bypass:
                    return orig_cls.putrequest(self, method, url, skip_host=skip_host,
                                               skip_accept_encoding=skip_accept_encoding)
                _OrigHTTP.putrequest(self, method, url, skip_host=True,
                                     skip_accept_encoding=skip_accept_encoding)
                self.putheader("Host", self._stub_host)
                self.putheader("X-Stub-Host", self._stub_host)
                self.putheader("X-Stub-Scheme", self._stub_scheme)
                self.putheader("X-Stub-Step", _STEP)
                self.putheader("X-Stub-Pid", str(os.getpid()))

        _StubConn.__name__ = orig_cls.__name__
        return _StubConn

    http.client.HTTPConnection = _make_stub_conn(_OrigHTTP, "http")
    http.client.HTTPSConnection = _make_stub_conn(_OrigHTTPS, "https")

if _TRACE_FILE:
    def _write_trace():
        try:
            ru = resource.getrusage(resource.RUSAGE_SELF)
            rec = {
                "kind": "proc",
                "pid": os.getpid(),
                "ppid": os.getppid(),
                "step": _STEP,
                "argv": sys.argv,
                "t0": _T0,
                "t1": time.monotonic(),
                "user_cpu": round(ru.ru_utime, 4),
                "sys_cpu": round(ru.ru_stime, 4),
            }
            fd = os.open(_TRACE_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, (json.dumps(rec) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        except Exception:
            pass

    atexit.register(_write_trace)
'''


# ---------------------------------------------------------------------------
# Run one full live scan and collect every metric + exact output fingerprint
# ---------------------------------------------------------------------------
def _http_json(url: str, data: dict | None = None, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(
        url,
        data=(json.dumps(data).encode("utf-8") if data is not None else None),
        headers=({"Content-Type": "application/json"} if data is not None else {}),
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _http_text(url: str, timeout: float = 15.0) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8")


def run_one_scan(ultra_src: pathlib.Path, no_cse: bool = False, new_conn_delay: float = 0.035, no_cf503: bool = False) -> dict:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="noc-bench-"))
    shim_dir = tmp / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_SRC, encoding="utf-8")
    trace_file = tmp / "trace.jsonl"

    app_dir = tmp / "ultra"
    shutil.copytree(
        ultra_src,
        app_dir,
        ignore=shutil.ignore_patterns("webscans", ".live_sessions", "exports", "campaigns", ".env*", "__pycache__", "slugs_cache.json"),
    )

    stub = StubServer(app_dir / "bruqi_detection_map.json", new_conn_delay=new_conn_delay, no_cf503=no_cf503)
    stub.start()
    ultra_port = free_port()
    base_url = f"http://127.0.0.1:{ultra_port}"

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp),
        "HOST": "127.0.0.1",
        "PORT": str(ultra_port),
        "SCAN_ENABLED": "1",
        "INCOGNITON_DISABLE": "1",
        "PYTHONPATH": str(shim_dir) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
        "ULTRA_STUB_PORT": str(stub.port),
        "ULTRA_TRACE_FILE": str(trace_file),
        "ULTRA_STUB_FORCE_STDLIB": "1",
    }
    if not no_cse:
        env["GOOGLE_API_KEY"] = "stub-google-key"
        env["GOOGLE_CSE_ID"] = "stub-cse-cx"

    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=app_dir,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )

    try:
        # Wait for healthz
        for _ in range(100):
            try:
                if urllib.request.urlopen(base_url + "/healthz", timeout=1).status == 200:
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("ultra server did not start")

        t_scan_start = time.monotonic()
        resp = _http_json(
            base_url + "/api/scan",
            {"handle": HANDLE, "aliases": [], "no_cse": no_cse, "no_variations": False},
        )
        assert resp.get("ok"), f"scan start failed: {resp}"
        slug = resp["slug"]

        first_leak_s = None
        first_cse_s = None
        max_total_seen = 0
        count_dropped = False
        drop_details = []
        poll_samples = []

        while True:
            now = time.monotonic()
            elapsed = now - t_scan_start
            if elapsed > 300:
                raise TimeoutError("scan exceeded 300s safety cap")
            st = _http_json(f"{base_url}/api/state?job={slug}")
            rep = st.get("report") or {}
            tot = int(rep.get("total") or 0)
            scan = st.get("scan") or {}
            if tot > 0 and first_leak_s is None:
                first_leak_s = round(elapsed, 3)
            if (rep.get("cse_sites") or (st.get("asset_counts") or {}).get("gimages")) and first_cse_s is None:
                first_cse_s = round(elapsed, 3)
            if tot < max_total_seen:
                count_dropped = True
                drop_details.append((round(elapsed, 2), max_total_seen, tot))
            max_total_seen = max(max_total_seen, tot)
            poll_samples.append((round(elapsed, 2), tot, scan.get("phase", ""), scan.get("status", "")))
            if not scan.get("running"):
                t_scan_end = time.monotonic()
                final_state = st
                break
            time.sleep(0.25)

        wall_s = round(t_scan_end - t_scan_start, 3)

        # Wait for producer_session (1.5s poll loop) to publish the settled phase=="done" report
        for _ in range(30):
            final_state = _http_json(f"{base_url}/api/state?job={slug}")
            if (final_state.get("report") or {}).get("phase") == "done":
                break
            time.sleep(0.2)
        final_assets = _http_json(f"{base_url}/api/assets?job={slug}")
        links_all = sorted(ln for ln in _http_text(f"{base_url}/api/links?job={slug}").splitlines() if ln.strip())
        links_likely = sorted(ln for ln in _http_text(f"{base_url}/api/links?job={slug}&bucket=LIKELY").splitlines() if ln.strip())
        links_possible = sorted(ln for ln in _http_text(f"{base_url}/api/links?job={slug}&bucket=POSSIBLE").splitlines() if ln.strip())

        # Also inspect exact DMCA export files on disk
        prefix = final_state.get("prefix") or ""
        exdir = app_dir / "exports" / f"{prefix}_latest"
        export_likely = sorted(
            ln.strip() for ln in (exdir / "live_for_dmca_form.txt").read_text(encoding="utf-8").splitlines() if ln.strip()
        ) if (exdir / "live_for_dmca_form.txt").exists() else []
        export_possible = sorted(
            ln.strip() for ln in (exdir / "verify_first_name_on_page.txt").read_text(encoding="utf-8").splitlines() if ln.strip()
        ) if (exdir / "verify_first_name_on_page.txt").exists() else []
        export_media = sorted(
            ln.strip() for ln in (exdir / "direct_media_urls.txt").read_text(encoding="utf-8").splitlines() if ln.strip()
        ) if (exdir / "direct_media_urls.txt").exists() else []

        # Stop server cleanly so its atexit trace flushes
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
            proc.wait()

        # Analyze stub request logs & subprocess traces
        reqs = list(stub.requests)
        procs = []
        if trace_file.exists():
            for ln in trace_file.read_text(encoding="utf-8").splitlines():
                try:
                    procs.append(json.loads(ln))
                except Exception:
                    pass

        analysis = analyze_trace(reqs, procs, t_scan_start, t_scan_end)
        rep = final_state.get("report") or {}
        output_sig = {
            "total": rep.get("total", 0),
            "likely": rep.get("likely", 0),
            "possible": rep.get("possible", 0),
            "direct_media": rep.get("direct_media", 0),
            "pages": rep.get("pages", 0),
            "domains": sorted((d["domain"], d["n"]) for d in (rep.get("domains") or [])),
            "aliases": sorted(rep.get("aliases") or []),
            "cse_sites": sorted(s["domain"] for s in (rep.get("cse_sites") or [])),
            "gallery_count": len(final_assets.get("gallery") or []),
            "gimages_count": len(final_assets.get("gimages") or []),
            "links_all_count": len(links_all),
            "links_all_sha": hashlib.sha256("\n".join(links_all).encode()).hexdigest()[:16],
            "export_likely_count": len(export_likely),
            "export_likely_sha": hashlib.sha256("\n".join(export_likely).encode()).hexdigest()[:16],
            "export_possible_count": len(export_possible),
            "export_possible_sha": hashlib.sha256("\n".join(export_possible).encode()).hexdigest()[:16],
            "export_media_count": len(export_media),
            "export_media_sha": hashlib.sha256("\n".join(export_media).encode()).hexdigest()[:16],
            "links_all": links_all,
            "export_likely": export_likely,
            "export_possible": export_possible,
            "export_media": export_media,
        }

        return {
            "wall_s": wall_s,
            "first_leak_s": first_leak_s,
            "first_cse_s": first_cse_s,
            "count_dropped": count_dropped,
            "drop_details": drop_details,
            "scan_rc": (final_state.get("scan") or {}).get("rc"),
            "scan_lines_tail": ((final_state.get("scan") or {}).get("lines") or [])[-20:],
            "analysis": analysis,
            "output": output_sig,
        }
    finally:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
            proc.wait()
        stub.stop()
        shutil.rmtree(tmp, ignore_errors=True)


def _union_s(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    iv = sorted(intervals)
    tot = 0.0
    a, b = iv[0]
    for x, y in iv[1:]:
        if x <= b:
            b = max(b, y)
        else:
            tot += b - a
            a, b = x, y
    return round(tot + (b - a), 3)


def analyze_trace(reqs: list[dict], procs: list[dict], t_start: float, t_end: float) -> dict:
    by_step = defaultdict(lambda: {"calls": 0, "wait_sum_s": 0.0, "bytes": 0, "reused": 0, "hosts": set(), "intervals": []})
    by_host = Counter()
    url_steps = defaultdict(list)
    cse_calls = 0

    for r in reqs:
        step = r["step"]
        st = by_step[step]
        st["calls"] += 1
        st["wait_sum_s"] += r["wait"]
        st["bytes"] += r["bytes"]
        if r["reused"]:
            st["reused"] += 1
        st["hosts"].add(r["host"])
        st["intervals"].append((max(t_start, r["t0"]), min(t_end, r["t1"])))
        by_host[r["host"]] += 1
        url_steps[r["url"]].append(step)
        if r["host"] in ("www.googleapis.com", "googleapis.com"):
            cse_calls += 1

    # Repeated URL fetches (total extra fetches beyond 1st fetch of each URL)
    repeat_total = 0
    repeat_cross_step = 0
    repeat_same_step = 0
    repeat_pairs = Counter()
    top_repeated = []
    for url, steps in url_steps.items():
        if len(steps) > 1:
            extra = len(steps) - 1
            repeat_total += extra
            if len(set(steps)) > 1:
                repeat_cross_step += extra
                repeat_pairs[tuple(steps)] += 1
            else:
                repeat_same_step += extra
            top_repeated.append((len(steps), url, steps))
    top_repeated.sort(key=lambda x: (-x[0], x[1]))

    # Subprocess summary
    proc_summary = []
    total_user_cpu = 0.0
    total_sys_cpu = 0.0
    for p in sorted(procs, key=lambda x: x["t0"]):
        if p["step"] == "live_stream_site.py":
            continue
        dur = round(p["t1"] - p["t0"], 3)
        total_user_cpu += p["user_cpu"]
        total_sys_cpu += p["sys_cpu"]
        # Identify partial vs full crawl
        argv = p.get("argv") or []
        label = p["step"]
        if label == "leak_crawler.py":
            label = "leak_crawler(partial)" if "--fast" in argv else "leak_crawler(full)"
        elif label == "pipeline_steps.py":
            only = ""
            if "--only" in argv:
                i = argv.index("--only")
                if i + 1 < len(argv):
                    only = argv[i + 1]
            label = f"pipeline_steps({only}{',partial' if '--partial-crawl' in argv else ''})"
        proc_summary.append({
            "label": label,
            "pid": p["pid"],
            "rel_start_s": round(p["t0"] - t_start, 3),
            "rel_end_s": round(p["t1"] - t_start, 3),
            "wall_s": dur,
            "user_cpu": p["user_cpu"],
            "sys_cpu": p["sys_cpu"],
        })

    step_table = {}
    for step, st in sorted(by_step.items()):
        step_table[step] = {
            "calls": st["calls"],
            "unique_hosts": len(st["hosts"]),
            "wait_sum_s": round(st["wait_sum_s"], 3),
            "wait_union_s": _union_s(st["intervals"]),
            "reused_conns": st["reused"],
            "bytes": st["bytes"],
        }

    all_http_union = _union_s([(max(t_start, r["t0"]), min(t_end, r["t1"])) for r in reqs])
    return {
        "total_calls": len(reqs),
        "unique_urls": len(url_steps),
        "cse_calls": cse_calls,
        "reused_conns": sum(1 for r in reqs if r["reused"]),
        "repeat_fetches_total": repeat_total,
        "repeat_cross_step": repeat_cross_step,
        "repeat_same_step": repeat_same_step,
        "top_repeat_patterns": [[list(k), v] for k, v in repeat_pairs.most_common(12)],
        "top_repeated_urls": top_repeated[:15],
        "by_step": step_table,
        "by_host_top20": by_host.most_common(20),
        "by_host_all": dict(by_host),
        "http_active_union_s": all_http_union,
        "subprocess_count": len(proc_summary),
        "total_child_user_cpu_s": round(total_user_cpu, 3),
        "total_child_sys_cpu_s": round(total_sys_cpu, 3),
        "subprocesses": proc_summary,
    }


def diff_outputs(base_out: dict, pr_out: dict) -> list[str]:
    diffs = []
    for k in ("export_likely", "export_possible", "export_media", "links_all", "domains", "aliases", "cse_sites"):
        if base_out.get(k) != pr_out.get(k):
            if isinstance(base_out.get(k), list) and isinstance(pr_out.get(k), list):
                sb, sp = set(map(str, base_out[k])), set(map(str, pr_out[k]))
                diffs.append(f"{k}: base={len(base_out[k])} pr={len(pr_out[k])} missing={len(sb-sp)} extra={len(sp-sb)}")
            else:
                diffs.append(f"{k}: base={base_out.get(k)} != pr={pr_out.get(k)}")
    return diffs


def check_host_caps(base_hosts: dict, pr_hosts: dict) -> list[str]:
    violations = []
    for h, n_pr in pr_hosts.items():
        n_base = base_hosts.get(h, 0)
        if n_pr > n_base:
            violations.append(f"{h}: {n_base} -> {n_pr} (+{n_pr - n_base})")
    return violations


def print_report(res: dict):
    a = res["analysis"]
    o = res["output"]
    print(f"\n=== ULTRA SCAN MAP ===")
    print(f"wall={res['wall_s']}s  first_leak={res['first_leak_s']}s  first_cse={res['first_cse_s']}s  "
          f"rc={res['scan_rc']}  count_dropped={res['count_dropped']}")
    print(f"found: total={o['total']} likely={o['likely']} possible={o['possible']} "
          f"direct_media={o['direct_media']} pages={o['pages']} domains={len(o['domains'])} "
          f"gallery={o['gallery_count']} gimages={o['gimages_count']}")
    print(f"export: likely={o['export_likely_count']}({o['export_likely_sha']}) "
          f"possible={o['export_possible_count']}({o['export_possible_sha']}) "
          f"media={o['export_media_count']}({o['export_media_sha']}) "
          f"api_links={o['links_all_count']}({o['links_all_sha']})")
    print(f"calls={a['total_calls']} unique_urls={a['unique_urls']} cse_calls={a['cse_calls']} "
          f"reused_conns={a['reused_conns']} repeat_fetches={a['repeat_fetches_total']} "
          f"(cross_step={a['repeat_cross_step']}, same_step={a['repeat_same_step']})")
    print(f"subprocesses={a['subprocess_count']} child_cpu={a['total_child_user_cpu_s']}u+{a['total_child_sys_cpu_s']}s "
          f"http_active_union={a['http_active_union_s']}s")
    print("\n-- HTTP by step --")
    for step, st in a["by_step"].items():
        print(f"  {step:24s} calls={st['calls']:4d} hosts={st['unique_hosts']:3d} "
              f"wait_sum={st['wait_sum_s']:6.2f}s wait_union={st['wait_union_s']:5.2f}s reused={st['reused_conns']:4d}")
    print("\n-- Top repeated URL patterns (cross-step) --")
    for pat, cnt in a["top_repeat_patterns"][:8]:
        print(f"  {cnt:4d}x  {' -> '.join(pat)}")
    print("\n-- Subprocess timeline --")
    for p in a["subprocesses"]:
        print(f"  [{p['rel_start_s']:6.2f}s -> {p['rel_end_s']:6.2f}s] ({p['wall_s']:5.2f}s, "
              f"cpu={p['user_cpu']+p['sys_cpu']:4.2f}s) {p['label']}")


def main():
    ap = argparse.ArgumentParser(description="Benchmark & profile one full ultra/ scan on a local stub.")
    ap.add_argument("--ultra-dir", default=str(ROOT / "ultra"))
    ap.add_argument("--compare", nargs=2, metavar=("BASE_ULTRA", "PR_ULTRA"),
                    help="Interleaved comparison (base, pr, pr, base) with output diff & host-call cap check.")
    ap.add_argument("--no-cse", action="store_true")
    ap.add_argument("--no-cf503", action="store_true", help="Replace CF-503 hosts with fast 404s to measure non-503 speedup too.")
    ap.add_argument("--new-conn-delay", type=float, default=0.035)
    ap.add_argument("--out", default="", help="Optional JSON path to save full trace summary.")
    args = ap.parse_args()

    if args.compare:
        base_dir, pr_dir = pathlib.Path(args.compare[0]), pathlib.Path(args.compare[1])
        order = [("base", base_dir), ("pr", pr_dir), ("pr", pr_dir), ("base", base_dir)]
        runs = {"base": [], "pr": []}
        for idx, (tag, path) in enumerate(order, 1):
            print(f"\n>>> Run {idx}/4 [{tag}] ({path}) ...", flush=True)
            res = run_one_scan(path, no_cse=args.no_cse, new_conn_delay=args.new_conn_delay, no_cf503=args.no_cf503)
            runs[tag].append(res)
            print(f"    wall={res['wall_s']}s first_leak={res['first_leak_s']}s "
                  f"calls={res['analysis']['total_calls']} repeats={res['analysis']['repeat_fetches_total']} "
                  f"likely={res['output']['export_likely_count']}({res['output']['export_likely_sha']}) "
                  f"dropped={res['count_dropped']}", flush=True)

        b_walls = [r["wall_s"] for r in runs["base"]]
        p_walls = [r["wall_s"] for r in runs["pr"]]
        b_fl = [r["first_leak_s"] for r in runs["base"] if r["first_leak_s"] is not None]
        p_fl = [r["first_leak_s"] for r in runs["pr"] if r["first_leak_s"] is not None]
        b_med, b_max = statistics.median(b_walls), max(b_walls)
        p_med, p_max = statistics.median(p_walls), max(p_walls)
        diffs = diff_outputs(runs["base"][0]["output"], runs["pr"][0]["output"])
        host_viols = check_host_caps(runs["base"][0]["analysis"]["by_host_all"],
                                     runs["pr"][0]["analysis"]["by_host_all"])
        print("\n=== INTERLEAVED COMPARISON (base, pr, pr, base) ===")
        print(f"base wall: median={b_med:.2f}s worst={b_max:.2f}s {b_walls}")
        print(f"pr   wall: median={p_med:.2f}s worst={p_max:.2f}s {p_walls}  "
              f"({(1 - p_med / b_med) * 100:+.1f}% saved, {b_med - p_med:+.2f}s)")
        print(f"base first_leak: median={statistics.median(b_fl):.2f}s  pr first_leak: median={statistics.median(p_fl):.2f}s")
        print(f"base calls={runs['base'][0]['analysis']['total_calls']} -> pr calls={runs['pr'][0]['analysis']['total_calls']}")
        print(f"cse_calls: base={runs['base'][0]['analysis']['cse_calls']} pr={runs['pr'][0]['analysis']['cse_calls']}")
        print(f"count_dropped: base={any(r['count_dropped'] for r in runs['base'])} pr={any(r['count_dropped'] for r in runs['pr'])}")
        print(f"output_diffs: {diffs or 'NONE (100% identical)'}")
        print(f"host_call_violations: {host_viols or 'NONE'}")
        if args.out:
            summary = {"base": runs["base"], "pr": runs["pr"], "diffs": diffs, "host_violations": host_viols}
            pathlib.Path(args.out).write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return

    res = run_one_scan(pathlib.Path(args.ultra_dir), no_cse=args.no_cse, new_conn_delay=args.new_conn_delay, no_cf503=args.no_cf503)
    print_report(res)
    if args.out:
        pathlib.Path(args.out).write_text(json.dumps(res, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
