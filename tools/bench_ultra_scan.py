#!/usr/bin/env python3
"""Repeatable end-to-end scan profiler & benchmark for ultra/ (NOC).

Runs the REAL ultra/live_stream_site.py + full pipeline_steps.py subprocesses
on 127.0.0.1 against a deterministic local stub server that imitates all 380
verified hosts in ultra/bruqi_detection_map.json:
  - 150-post sequential gallery (nudogram.com, catches cutting --item-depth)
  - 120s-budget host (thefappening.plus, catches cutting --per-domain-budget)
  - Q1 -N sibling gallery (fapello.com/janedoee-5/, catches dropping sibling probe)
  - new-alias expansion host (leakgallery.com -> janedoxe -> onlytreon.com/janedoxe/)
  - 4 fail-once-then-succeed hosts (plain 503, 429, reset, timeout — catches removing retries)
  - dynamic 429 rate-limit enforcement when full-crawl hosts are hit faster than main
  - permanent Cloudflare 503/403, redirects, search echoes, hanging/reset/slow hosts
  - synthetic Google CSE + thumbnails

Works against unmodified main AND any PR branch via a temp PYTHONPATH
sitecustomize.py that:
  1) Hard-blocks any non-loopback connect, connect_ex, UDP sendto, getaddrinfo,
     gethostbyname, plus prepends a failing `curl` binary to PATH.
  2) Routes all non-loopback http.client/urllib traffic to the local stub while
     preserving original URLs, hosts, schemes, redirects, and keep-alive reuse.
  3) Logs every subprocess PID/PGID at startup (for clean SIGTERM cleanup) and
     start/end + user/sys CPU seconds at exit.

Usage (on jaka, inside suite-slot):
  python3 tools/bench_ultra_scan.py --ultra-dir ultra --out /tmp/noc-base.json
  python3 tools/bench_ultra_scan.py --compare main_ultra pr_ultra --runs 2
"""
from __future__ import annotations

import argparse
import hashlib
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
import stat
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
EXPAND_ALIAS = "janedoxe"  # fuzzy ratio 0.875 to janedoee; contains no seed stem -> triggers --expand
SIBLING_SLUG = "janedoee-5"


class _BenchTerminated(BaseException):
    pass


# ---------------------------------------------------------------------------
# Reusable helpers (structured for easy sharing with tools/ultra_bench_common.py)
# ---------------------------------------------------------------------------
def make_synthetic_jpeg(seed: int = 0, skin_tone: bool = True, min_bytes: int = 3600) -> bytes:
    from PIL import Image
    im = Image.new("RGB", (180, 220))
    px = []
    for y in range(220):
        for x in range(180):
            if skin_tone:
                r = 210 + ((x + seed * 17) % 30) - (y // 15)
                g = 150 + ((y + seed * 13) % 25) - (x // 20)
                b = 110 + ((x ^ y ^ seed) % 20)
                if (x + seed * 11) % 37 < 4:
                    r, g, b = 45 + (seed * 7) % 30, 50, 65
            else:
                r, g, b = (x + seed * 29) % 256, (y + seed * 17) % 256, (x ^ y) % 256
            px.append((max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))))
    im.putdata(px)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    data = buf.getvalue()
    if len(data) < min_bytes:
        data += b"\x00" * (min_bytes - len(data))
    return data


_JPEG_CACHE: dict[int, bytes] = {}
_JPEG_LOCK = threading.Lock()


def synthetic_jpeg(key: str) -> bytes:
    idx = int(hashlib.md5(key.encode("utf-8")).hexdigest()[:4], 16) % 32
    with _JPEG_LOCK:
        if idx not in _JPEG_CACHE:
            _JPEG_CACHE[idx] = make_synthetic_jpeg(idx)
        return _JPEG_CACHE[idx]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def copy_ultra_tree(src: pathlib.Path, dst: pathlib.Path) -> None:
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(
            "webscans", ".live_sessions", "exports", "campaigns", ".env*", "__pycache__", "slugs_cache.json"
        ),
    )


def install_failing_curl(bin_dir: pathlib.Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    curl_bin = bin_dir / "curl"
    curl_bin.write_text('#!/bin/sh\necho "ULTRA_STUB blocked curl" >&2\nexit 97\n', encoding="utf-8")
    curl_bin.chmod(curl_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def kill_recorded_pgrps(pids_file: pathlib.Path, extra_pids: list[int] | None = None) -> None:
    pgrps: set[int] = set()
    pids: set[int] = set()
    if pids_file.exists():
        for ln in pids_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = ln.strip().split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                pids.add(int(parts[0]))
                pgrps.add(int(parts[1]))
    for p in (extra_pids or []):
        if p and p > 0:
            pids.add(p)
            try:
                pgrps.add(os.getpgid(p))
            except OSError:
                pass
    my_pgid = os.getpgrp()
    pgrps.discard(my_pgid)
    pids.discard(os.getpid())

    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pg in list(pgrps):
            try:
                os.killpg(pg, sig)
            except OSError:
                pass
        for pid in list(pids):
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        if sig == signal.SIGTERM:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                alive = False
                for pid in list(pids):
                    try:
                        os.kill(pid, 0)
                        alive = True
                        break
                    except OSError:
                        pass
                if not alive:
                    return
                time.sleep(0.05)


# ---------------------------------------------------------------------------
# Deterministic host behavior model over ultra/bruqi_detection_map.json
# ---------------------------------------------------------------------------
def build_host_model(dmap_path: pathlib.Path, no_cf503: bool = False):
    dmap = json.load(open(dmap_path, encoding="utf-8"))
    verified = {d: v for d, v in dmap.items() if v.get("verified") and v.get("check_url")}

    # Sequential gallery hosts:
    # - fapello.com: grid_url + linked janedoee-2 + UNLINKED Q1 sibling janedoee-5
    # - nudogram.com: 150-post sequential gallery (catches cutting --item-depth)
    # - thefappening.plus: 90 slow posts (1.08s) + slow plain-503 on post 91 (6.5s x 3 retries
    #   = 25.5s) -> deterministically hits 120s budget at the exact same post 91 on both main
    #   and faster PRs, while cutting --per-domain-budget to 75s/90s drops posts and fails diff.
    seq_hit_hosts = {
        "fapello.com": {"posts": 12, "delay": 0.05, "grid": True, "handle_only": True, "sibling": True},
        "nudogram.com": {"posts": 150, "delay": 0.05, "handle_only": True},
        "thefappening.plus": {"posts": 90, "delay": 1.08, "budget_cap_503_delay": 6.5, "handle_only": True},
        "fapeza.com": {"posts": 10, "delay": 0.06},
        "fapexy.com": {"posts": 8, "delay": 0.06},
        # /search returns 403 challenge while profile at -1 is open (catches skipping search blind probes)
        "fapopedia.net": {"posts": 7, "delay": 0.05, "search_403_minus1": True},
        "xxxbp.tv": {"posts": 6, "delay": 0.05},
        "wildskirts.com": {"posts": 9, "delay": 0.07},
    }
    # Profile / paginated / redirect / hashed / fail-once / expand-alias hit hosts:
    # - 6 fail-once-then-succeed hosts on ?page=2 (plain 503, 429, reset, timeout, CF 503 challenge, CF 1015 429)
    # - fapachi.com title-harvest page also serves a 503 challenge once before revealing jdoeex
    # - picazor.com serves small 404 with ddos-guard.net footer while profile at -1 is open
    # - onlytreon.com also hosts unique links ONLY under EXPAND_ALIAS (janedoxe)
    profile_hit_hosts = {
        "nudostar.tv": {"pages": 3, "delay": 0.05, "mode": "real_page_q"},
        "leakedmodels.com": {"pages": 2, "delay": 0.06, "mode": "real_page_slash"},
        "masterfap.net": {"pages": 1, "delay": 0.05, "mode": "ignore_page_q", "redirect_profile": True},
        "topfapgirls.net": {"pages": 2, "delay": 0.05, "mode": "real_page_q", "fail_once": "503"},
        "prothots.com": {"pages": 2, "delay": 0.05, "mode": "real_page_q", "fail_once": "429"},
        "gotanynudes.com": {"pages": 2, "delay": 0.05, "mode": "real_page_q", "fail_once": "reset"},
        "fapachi.com": {"pages": 2, "delay": 0.06, "mode": "real_page_q", "fail_once": "timeout", "title_fail_once_cf503": True},
        "onlytreon.com": {"pages": 1, "delay": 0.08, "mode": "redirect_page_q", "expand_alias": EXPAND_ALIAS},
        "thothd.com": {"pages": 2, "delay": 0.06, "mode": "hashed"},
        "picazor.com": {"pages": 1, "delay": 0.05, "mode": "ignore_page_q", "ddos404_minus1": True},
        "erothots.co": {"pages": 1, "delay": 0.05, "mode": "search_hit"},
        "fapelloleaks.com": {"pages": 1, "delay": 0.05, "mode": "search_hit"},
    }
    cf_503_hosts = set() if no_cf503 else {"fapodrop.com", "hotleaks.tv"}
    cf_403_hosts = {"fapfappy.com"}
    echo_hosts = {"xxbrits.com", "thotbook.tv"}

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
            n_ex = len(extra_profile_hits)
            extra_profile_hits.add(d)
            if n_ex == 0:
                profile_hit_hosts[d] = {"pages": 2, "delay": 0.06, "mode": "real_page_q", "fail_once": "cf503"}
            elif n_ex == 1:
                profile_hit_hosts[d] = {"pages": 2, "delay": 0.06, "mode": "real_page_q", "fail_once": "cf429"}
            else:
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
# Local HTTP/1.1 Keep-Alive Stub Server with active-request & rate tracking
# ---------------------------------------------------------------------------
class StubServer:
    def __init__(self, dmap_path: pathlib.Path, new_conn_delay: float = 0.035, no_cf503: bool = False):
        self.model = build_host_model(dmap_path, no_cf503=no_cf503)
        self.new_conn_delay = new_conn_delay
        self.stop_event = threading.Event()
        self.log_lock = threading.Lock()
        self.requests: list[dict] = []
        self._active_reqs: dict[int, dict] = {}
        self._next_req_id = 0
        self._attempt_lock = threading.Lock()
        self._fail_once_last_t: dict[tuple[str, str], float] = {}
        self._fail_once_recovered: set[tuple[str, str]] = set()
        # Full-crawl per-host rate guard: return 429 when hit faster than main's 0.4s politeness
        self._rate_lock = threading.Lock()
        self._full_last_t0: dict[str, float] = {}
        self._full_in_flight: Counter = Counter()
        self._expected_redirects: dict[tuple[str, str], float] = {}
        self.port = free_port()
        self._server = self._build_server()
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )

    def start(self):
        self._thread.start()

    def stop(self):
        self.stop_event.set()
        self._server.shutdown()
        self._server.server_close()

    def snapshot_requests(self, t_end: float) -> list[dict]:
        """Return completed requests PLUS any requests still hanging/in-flight at t_end."""
        with self.log_lock:
            out = list(self.requests)
            for r in self._active_reqs.values():
                hang = dict(r)
                hang["t1"] = max(r["t0"], t_end)
                hang["wait"] = round(hang["t1"] - hang["t0"], 4)
                hang["status"] = 0
                hang["bytes"] = 0
                hang["hanging"] = True
                out.append(hang)
        return out

    def _sleep(self, seconds: float) -> bool:
        if seconds <= 0:
            return True
        return not self.stop_event.wait(seconds)

    def _begin_req(self, entry: dict) -> int:
        with self.log_lock:
            self._next_req_id += 1
            rid = self._next_req_id
            self._active_reqs[rid] = entry
            return rid

    def _finish_req(self, rid: int, t1: float, status: int, nbytes: int):
        with self.log_lock:
            entry = self._active_reqs.pop(rid, None)
            if entry is not None:
                entry["t1"] = t1
                entry["wait"] = round(t1 - entry["t0"], 4)
                entry["status"] = status
                entry["bytes"] = nbytes
                self.requests.append(entry)

    def _should_fail_once(self, host: str, path_q: str, t0: float) -> bool:
        """Fail first attempt; succeed ONLY if a retry arrives within 15s (so a later
        --expand Pass 2 cannot mask removing retries). Once recovered, stays 200."""
        key = (host, path_q)
        with self._attempt_lock:
            if key in self._fail_once_recovered:
                return False
            prev = self._fail_once_last_t.get(key)
            if prev is not None and 0.0 <= (t0 - prev) <= 15.0:
                self._fail_once_recovered.add(key)
                return False
            self._fail_once_last_t[key] = t0
            return True

    def _note_redirect(self, location: str):
        sp = urllib.parse.urlsplit(location)
        host = (sp.hostname or "").lower()
        pq = sp.path + (f"?{sp.query}" if sp.query else "")
        if host:
            with self._rate_lock:
                self._expected_redirects[(host, pq)] = time.monotonic() + 3.0

    def _consume_redirect(self, orig_host: str, path_q: str, now: float) -> bool:
        with self._rate_lock:
            exp = self._expected_redirects.get((orig_host, path_q))
            if exp is not None and exp >= now:
                self._expected_redirects.pop((orig_host, path_q), None)
                return True
        return False

    def _is_full_crawl_rate_guarded(self, step: str, orig_host: str, base: str, path: str, query: str) -> bool:
        """True for non-Google, non-media, non-hanging full-crawl requests (except fail-once ?page=2)."""
        if step != "leak_crawler(full)":
            return False
        if base in ("googleapis.com", "gstatic.com", "google.com") or orig_host == "encrypted-tbn0.gstatic.com":
            return False
        if re.search(r"\.(jpe?g|png|webp)(\?|$)", path, re.I):
            return False
        if base in self.model["hanging"]:
            return False
        cfg = self.model["profile_hits"].get(base)
        if cfg and cfg.get("fail_once"):
            qs = urllib.parse.parse_qs(query)
            if "page" in qs and qs["page"][0] == "2":
                return False
        return True

    def _build_server(self):
        stub = self

        class ReuseThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True
            request_queue_size = 128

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

                base = orig_host[4:] if orig_host.startswith("www.") else orig_host
                sp = urllib.parse.urlsplit(path_q)
                is_redir = stub._consume_redirect(orig_host, path_q, t0)
                rid = stub._begin_req({
                    "t0": t0, "t1": t0, "wait": 0.0,
                    "step": step, "pid": pid, "host": orig_host, "url": orig_url,
                    "status": 0, "bytes": 0, "reused": conn_reused, "hanging": False,
                    "redirect_follow": is_redir,
                })

                guarded = (not is_redir) and stub._is_full_crawl_rate_guarded(step, orig_host, base, sp.path, sp.query)
                rate_limited = False
                if guarded:
                    with stub._rate_lock:
                        prev = stub._full_last_t0.get(orig_host, 0.0)
                        if stub._full_in_flight[orig_host] >= 1 or (prev > 0.0 and (t0 - prev) < 0.32):
                            rate_limited = True
                        stub._full_last_t0[orig_host] = t0
                        if not rate_limited:
                            stub._full_in_flight[orig_host] += 1

                try:
                    if rate_limited:
                        body = b"<html><title>429 Too Many Requests</title><body>rate limited</body></html>"
                        stub._finish_req(rid, time.monotonic(), 429, len(body))
                        try:
                            self._send(429, body)
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            self.close_connection = True
                        return

                    if not conn_reused and stub.new_conn_delay > 0:
                        if not stub._sleep(stub.new_conn_delay):
                            return

                    code, ctype, body, extra = stub._dispatch(orig_host, orig_scheme, path_q, t0)
                    if code == -1:
                        self.close_connection = True
                        stub._finish_req(rid, time.monotonic(), 0, 0)
                        try:
                            self.connection.close()
                        except OSError:
                            pass
                        return

                    if code in (301, 302, 303, 307, 308) and extra and extra.get("Location"):
                        stub._note_redirect(extra["Location"])

                    stub._finish_req(rid, time.monotonic(), code, len(body))
                    try:
                        self._send(code, body, ctype=ctype, extra=extra)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        self.close_connection = True
                finally:
                    if guarded and not rate_limited:
                        with stub._rate_lock:
                            stub._full_in_flight[orig_host] = max(0, stub._full_in_flight[orig_host] - 1)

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

    def _dispatch(self, host: str, scheme: str, path_q: str, t0: float):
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

        # 2) Direct media images (for build_gallery)
        if re.search(r"\.(jpe?g|png|webp)(\?|$)", path, re.I):
            self._sleep(0.04)
            return 200, "image/jpeg", synthetic_jpeg(host + path), None

        # 3) leakgallery.com Angular SSR + JSON API (reveals EXPAND_ALIAS = janedoxe)
        if base == "leakgallery.com" or host == "api.leakgallery.com":
            if host == "api.leakgallery.com":
                self._sleep(0.05)
                if len(segs) >= 2 and segs[0] == "profile":
                    slug = urllib.parse.unquote(segs[1]).lower()
                    page = int(segs[2]) if len(segs) >= 3 and segs[2].isdigit() else 1
                    if slug == EXPAND_ALIAS:
                        if page > 1:
                            return 200, "application/json", json.dumps({"mediaCount": 4, "medias": []}).encode(), None
                        medias = [
                            {"id": 900 + i, "file_path": f"content/{slug}/{slug}-{HANDLE}-exp-{i+1}.jpg"}
                            for i in range(4)
                        ]
                        return 200, "application/json", json.dumps({
                            "mediaCount": 4, "profile": {"username": slug}, "medias": medias,
                        }).encode(), None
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
                    # Includes EXPAND_ALIAS (janedoxe) so adapter_leakgallery fuzzy-discovers it
                    # and triggers leak_crawler --expand Pass 2!
                    ng = json.dumps({"models": [{"username": HANDLE}, {"username": "jane.doe"}, {"username": EXPAND_ALIAS}]})
                    html = (
                        f"<html><head><title>{HANDLE} / jane.doe Nude Leaks OnlyFans - LeakGallery</title></head>"
                        f"<body><a href='https://leakgallery.com/{HANDLE}/100'>{HANDLE}</a>"
                        f"<script id='ng-state'>{ng}</script>" + (" " * 400) + "</body></html>"
                    )
                    return 200, "text/html; charset=utf-8", html.encode(), None
                return 404, "text/html; charset=utf-8", b"<html><title>Not found</title></html>", None
            if segs and _is_exact_known_slug(segs[0]):
                html = (
                    f"<html><head><title>{HANDLE} / jane.doe Nude Leaks OnlyFans - LeakGallery</title></head>"
                    f"<body><h1>{HANDLE}</h1>" + (" " * 400) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None
            return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

        # 4) Hanging / reset / CF-blocked / slow-404 / redirect-404 hosts
        if base in self.model["hanging"]:
            self._sleep(22.0)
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

        # 6) Sequential gallery hit hosts (fapello, nudogram 150-post, thefappening 120s-budget, ...)
        if base in self.model["seq_hits"]:
            cfg = self.model["seq_hits"][base]
            handle_only = bool(cfg.get("handle_only"))

            def _seq_slug_ok(s: str) -> bool:
                sl = urllib.parse.unquote(s or "").strip().lower()
                if cfg.get("search_403_minus1"):
                    return sl == f"{HANDLE}-1"
                if cfg.get("sibling") and sl in (f"{HANDLE}-2", SIBLING_SLUG):
                    return True
                return sl == HANDLE if handle_only else _is_exact_known_slug(sl)

            def _posts_for(s: str) -> int:
                sl = urllib.parse.unquote(s or "").strip().lower()
                if cfg.get("sibling") and sl == f"{HANDLE}-2":
                    return 4
                if cfg.get("sibling") and sl == SIBLING_SLUG:
                    return 6
                return cfg["posts"]

            # fapello lazy-load grid: /ajax/model/{name}/page-{idx}/
            if cfg.get("grid") and path.startswith("/ajax/model/"):
                self._sleep(cfg["delay"])
                m = re.match(r"^/ajax/model/([^/]+)/page-(\d+)/?$", path)
                if not m or not _seq_slug_ok(m.group(1)):
                    return 404, "text/html; charset=utf-8", b"", None
                slug, pg = m.group(1).lower(), int(m.group(2))
                nposts = _posts_for(slug)
                per_page = 6
                start = (pg - 1) * per_page + 1
                if start > nposts:
                    return 200, "text/html; charset=utf-8", b"", None
                end = min(nposts, start + per_page - 1)
                links = "".join(f"<a href='https://{host}/{slug}/{i}/'>post {i}</a>" for i in range(start, end + 1))
                return 200, "text/html; charset=utf-8", f"<div>{links}</div>".encode(), None

            # Search page
            if "/search/" in path:
                self._sleep(0.05)
                if cfg.get("search_403_minus1"):
                    cf = b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
                    return 403, "text/html; charset=utf-8", cf, None
                qseg = segs[-1] if segs else ""
                if not (qseg.lower() == HANDLE if handle_only else _is_exact_known_slug(qseg)):
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                prof = f"https://{host}/models/{HANDLE}/" if base == "nudogram.com" else f"https://{host}/{HANDLE}/"
                extra_link = f"<a href='https://{host}/{HANDLE}-2/'>{HANDLE}-2</a>" if cfg.get("sibling") else ""
                html = (
                    f"<html><head><title>{HANDLE} / jane.doe Nude Leaks OnlyFans - {base}</title></head>"
                    f"<body><a href='{prof}' title='{HANDLE} gallery'>{HANDLE} leaks</a>{extra_link}"
                    f"<img src='https://{host}/media/{HANDLE}-thumb.jpg'>" + (" " * 350) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None

            # Numbered post page: /{slug}/{idx}/ or /models/{slug}/{idx}/ or /x/{slug}/{idx}
            if segs and segs[-1].isdigit() and len(segs) >= 2 and segs[-2] != "page":
                idx = int(segs[-1])
                slug = segs[-2].lower()
                nposts = _posts_for(slug)
                if not _seq_slug_ok(slug) or idx < 1 or idx > nposts:
                    if _seq_slug_ok(slug) and idx == nposts + 1 and cfg.get("budget_cap_503_delay"):
                        self._sleep(cfg["budget_cap_503_delay"])
                        return 503, "text/plain", b"Service Temporarily Unavailable", None
                    self._sleep(0.05)
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                self._sleep(cfg["delay"])
                tag = "sib" if slug == SIBLING_SLUG else ("srch403" if cfg.get("search_403_minus1") else "post")
                imgs = "".join(
                    f"<img src='https://{host}/content/{slug}/{slug}-{tag}-{idx}-{k}.jpg'>"
                    for k in (1, 2)
                )
                html = (
                    f"<html><head><title>{slug} photo {idx} - {base}</title></head>"
                    f"<body>{imgs}" + (" " * 350) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None

            # Pagination on profile
            if "/page/" in path:
                self._sleep(0.05)
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

            # Profile page
            self._sleep(0.05)
            slug_cand = segs[-1].lower() if segs else ""
            if not _seq_slug_ok(slug_cand):
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
            title_aliases = f"{HANDLE} / jane.doe Nude Leaks OnlyFans - {base}"
            tag = "sib-grid" if slug_cand == SIBLING_SLUG else ("srch403-grid" if cfg.get("search_403_minus1") else "grid")
            imgs = "".join(f"<img src='https://{host}/content/{slug_cand}/{slug_cand}-{tag}-{k}.jpg'>" for k in range(1, 5))
            html = (
                f"<html><head><title>{title_aliases}</title></head>"
                f"<body><h1>{slug_cand}</h1>{imgs}" + (" " * 350) + "</body></html>"
            )
            return 200, "text/html; charset=utf-8", html.encode(), None

        # 7) Profile / paginated / redirect / hashed / fail-once / expand-alias hosts
        if base in self.model["profile_hits"]:
            cfg = self.model["profile_hits"][base]
            mode = cfg["mode"]

            if cfg.get("redirect_profile") and path.startswith("/profile/") and len(segs) >= 2:
                self._sleep(cfg["delay"])
                slug_cand = segs[1].lower()
                if _is_exact_known_slug(slug_cand):
                    return 301, "text/plain", b"", {"Location": f"{scheme}://{host}/{slug_cand}/"}
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

            clean_segs = segs[:-2] if (len(segs) >= 2 and segs[-2] == "page" and segs[-1].isdigit()) else segs
            page_slash = int(segs[-1]) if (len(segs) >= 2 and segs[-2] == "page" and segs[-1].isdigit()) else None
            qs = urllib.parse.parse_qs(query)
            page_q = int(qs["page"][0]) if ("page" in qs and qs["page"][0].isdigit()) else None

            slug_cand = ""
            for s in reversed(clean_segs):
                if s.lower() not in ("models", "model", "tags", "tag", "search", "x", "profile"):
                    slug_cand = s.lower()
                    break

            # Special expand-alias page (reachable ONLY via --expand Pass 2)
            if cfg.get("expand_alias") and slug_cand == cfg["expand_alias"]:
                self._sleep(cfg["delay"])
                if page_q is not None:
                    return 301, "text/plain", b"", {"Location": f"{scheme}://{host}/{slug_cand}/"}
                if page_slash is not None:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                imgs = "".join(
                    f"<img src='https://{host}/img/{slug_cand}/{slug_cand}-{HANDLE}-expand-{k}.jpg'>"
                    for k in range(1, 5)
                )
                html = (
                    f"<html><head><title>{slug_cand} Leaks - {base}</title></head>"
                    f"<body><h1>{slug_cand}</h1>{imgs}" + (" " * 350) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None

            # Small 404 with ddos-guard.net footer while profile at -1 is open
            if cfg.get("ddos404_minus1"):
                self._sleep(cfg["delay"])
                if slug_cand != f"{HANDLE}-1":
                    nfd = b"<html><head><title>404 Not found</title></head><body>nothing <a href='https://ddos-guard.net/'>Protected by ddos-guard.net</a></body></html>"
                    return 404, "text/html; charset=utf-8", nfd, None
                if page_slash is not None:
                    return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None
                imgs = "".join(
                    f"<img src='https://{host}/img/{slug_cand}/{slug_cand}-ddos404-{k}.jpg'>"
                    for k in range(1, 6)
                )
                html = (
                    f"<html><head><title>{slug_cand} Leaks - {base}</title></head>"
                    f"<body><h1>{slug_cand}</h1>{imgs}" + (" " * 350) + "</body></html>"
                )
                return 200, "text/html; charset=utf-8", html.encode(), None

            if not _is_exact_known_slug(slug_cand):
                self._sleep(cfg["delay"])
                return 404, "text/html; charset=utf-8", b"<html><title>404</title></html>", None

            # Title-harvest URL (no trailing slash) serves a 503 challenge once, clearing on 2nd try
            if cfg.get("title_fail_once_cf503") and path == f"/{HANDLE}" and not query:
                if self._should_fail_once(base, path_q, t0):
                    self._sleep(0.05)
                    cf = b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
                    return 503, "text/html; charset=utf-8", cf, None

            # Fail-once-then-succeed on ?page=2 for HANDLE (503, 429, reset, timeout, CF 503, CF 1015 429)
            fail_kind = cfg.get("fail_once")
            if fail_kind and slug_cand == HANDLE and page_q == 2 and page_slash is None:
                if self._should_fail_once(base, path_q, t0):
                    if fail_kind == "503":
                        self._sleep(0.05)
                        return 503, "text/plain", b"Service Temporarily Unavailable", None
                    if fail_kind == "429":
                        self._sleep(0.05)
                        return 429, "text/plain", b"Too Many Requests", None
                    if fail_kind == "cf503":
                        self._sleep(0.05)
                        cf = b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
                        return 503, "text/html; charset=utf-8", cf, None
                    if fail_kind == "cf429":
                        self._sleep(0.05)
                        rl = f"<html><head><title>Access denied | {base} used Cloudflare to restrict access</title></head><body>Error 1015 You are being rate limited</body></html>".encode()
                        return 429, "text/html; charset=utf-8", rl, None
                    if fail_kind == "reset":
                        self._sleep(0.05)
                        return -1, "text/plain", b"", None
                    if fail_kind == "timeout":
                        self._sleep(9.5)  # exceeds leak_crawler's 8s timeout -> retry succeeds
                        return 504, "text/plain", b"Gateway Timeout", None

            self._sleep(cfg["delay"])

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
                ftag = f"-fo{fail_kind}" if (fail_kind and pg == 2 and slug_cand == HANDLE) else ""
                imgs = "".join(
                    f"<img src='https://{host}/img/{slug_cand}/{slug_cand}{ftag}-p{pg}-{k}.jpg'>"
                    for k in range(1, 6)
                )
            detail_links = "".join(
                f"<a href='https://{host}/gallery/{slug_cand}/{pg * 100 + k}' title='{slug_cand} gallery {pg}-{k}'>{slug_cand} set {k}</a>"
                for k in range(1, 3)
            )
            if base == "fapachi.com":
                title = f"{HANDLE} / jdoeex Nude Leaks OnlyFans - {base}"
            elif base == "nudostar.tv":
                title = f"{HANDLE} / jane.doe Nude Leaks OnlyFans - {base}"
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
# sitecustomize.py shim injected via PYTHONPATH (hard loopback + DNS + UDP guard)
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
_PIDS_FILE = os.environ.get("ULTRA_PIDS_FILE") or ""
_T0 = time.monotonic()
_STEP = os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else "python"
_HTTP_STEP = ("leak_crawler(partial)" if "--fast" in sys.argv else "leak_crawler(full)") if _STEP == "leak_crawler.py" else _STEP

if _PIDS_FILE:
    try:
        fd = os.open(_PIDS_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, f"{os.getpid()} {os.getpgrp()}\n".encode("ascii"))
        finally:
            os.close(fd)
    except Exception:
        pass

if _STUB_PORT:
    if os.environ.get("ULTRA_STUB_FORCE_STDLIB", "1") == "1":
        sys.modules["curl_cffi"] = None

    def _is_loopback_host(host):
        if host is None or host == "":
            return True
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        h = str(host).split(":")[0].lower().strip("[]")
        return h in ("127.0.0.1", "::1", "localhost")

    def _check_addr(address, op):
        if isinstance(address, tuple) and address:
            if not _is_loopback_host(address[0]):
                raise OSError(f"ULTRA_STUB blocked non-loopback {op} to {address[0]!r}")

    _ORIG_CONNECT = socket.socket.connect
    _ORIG_CONNECT_EX = socket.socket.connect_ex
    _ORIG_SENDTO = socket.socket.sendto
    _ORIG_GETADDRINFO = socket.getaddrinfo
    _ORIG_GETHOSTBYNAME = socket.gethostbyname

    def _guarded_connect(self, address):
        _check_addr(address, "connect")
        return _ORIG_CONNECT(self, address)

    def _guarded_connect_ex(self, address):
        _check_addr(address, "connect_ex")
        return _ORIG_CONNECT_EX(self, address)

    def _guarded_sendto(self, data, *args):
        if args:
            _check_addr(args[-1], "sendto")
        return _ORIG_SENDTO(self, data, *args)

    def _guarded_getaddrinfo(host, port, *args, **kwargs):
        if not _is_loopback_host(host):
            raise socket.gaierror(f"ULTRA_STUB blocked non-loopback getaddrinfo for {host!r}")
        return _ORIG_GETADDRINFO(host, port, *args, **kwargs)

    def _guarded_gethostbyname(hostname):
        if not _is_loopback_host(hostname):
            raise socket.gaierror(f"ULTRA_STUB blocked non-loopback gethostbyname for {hostname!r}")
        return _ORIG_GETHOSTBYNAME(hostname)

    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    socket.socket.sendto = _guarded_sendto
    socket.getaddrinfo = _guarded_getaddrinfo
    socket.gethostbyname = _guarded_gethostbyname

    _OrigHTTP = http.client.HTTPConnection
    _OrigHTTPS = http.client.HTTPSConnection

    def _make_stub_conn(orig_cls, scheme):
        class _StubConn(_OrigHTTP):
            def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs):
                self._stub_bypass = _is_loopback_host(host)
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
                    return orig_cls.putrequest(
                        self, method, url, skip_host=skip_host, skip_accept_encoding=skip_accept_encoding
                    )
                _OrigHTTP.putrequest(
                    self, method, url, skip_host=True, skip_accept_encoding=skip_accept_encoding
                )
                self.putheader("Host", self._stub_host)
                self.putheader("X-Stub-Host", self._stub_host)
                self.putheader("X-Stub-Scheme", self._stub_scheme)
                self.putheader("X-Stub-Step", _HTTP_STEP)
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


def run_one_scan(
    ultra_src: pathlib.Path,
    no_cse: bool = False,
    new_conn_delay: float = 0.035,
    no_cf503: bool = False,
    safety_cap_s: float = 720.0,
) -> dict:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="noc-bench-"))
    shim_dir = tmp / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_SRC, encoding="utf-8")
    bin_dir = tmp / "bin"
    install_failing_curl(bin_dir)
    trace_file = tmp / "trace.jsonl"
    pids_file = tmp / "pids.txt"

    app_dir = tmp / "ultra"
    copy_ultra_tree(ultra_src, app_dir)

    stub = StubServer(app_dir / "bruqi_detection_map.json", new_conn_delay=new_conn_delay, no_cf503=no_cf503)
    stub.start()
    ultra_port = free_port()
    base_url = f"http://127.0.0.1:{ultra_port}"

    env = {
        "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(tmp),
        "HOST": "127.0.0.1",
        "PORT": str(ultra_port),
        "SCAN_ENABLED": "1",
        "INCOGNITON_DISABLE": "1",
        "PYTHONPATH": str(shim_dir) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
        "ULTRA_STUB_PORT": str(stub.port),
        "ULTRA_TRACE_FILE": str(trace_file),
        "ULTRA_PIDS_FILE": str(pids_file),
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
    slug = ""
    old_sigterm = signal.getsignal(signal.SIGTERM)
    old_sigint = signal.getsignal(signal.SIGINT)

    def _on_term(signum, _frame):
        raise _BenchTerminated(f"signal {signum}")

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    try:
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

        while True:
            now = time.monotonic()
            elapsed = now - t_scan_start
            if elapsed > safety_cap_s:
                raise TimeoutError(f"scan exceeded {safety_cap_s}s safety cap")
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
            if not scan.get("running"):
                t_scan_end = time.monotonic()
                break
            time.sleep(0.25)

        wall_s = round(t_scan_end - t_scan_start, 3)

        # Wait for producer_session to publish the settled phase=="done" report
        final_state = st
        for _ in range(30):
            final_state = _http_json(f"{base_url}/api/state?job={slug}")
            if (final_state.get("report") or {}).get("phase") == "done":
                break
            time.sleep(0.2)

        final_assets = _http_json(f"{base_url}/api/assets?job={slug}")
        links_all = sorted(ln for ln in _http_text(f"{base_url}/api/links?job={slug}").splitlines() if ln.strip())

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

        # Snapshot requests INCLUDING any still hanging at scan end BEFORE tearing down stub
        reqs = stub.snapshot_requests(t_scan_end)

        kill_recorded_pgrps(pids_file, [proc.pid])
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass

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
            "total": int(rep.get("total") or 0),
            "likely": int(rep.get("likely") or 0),
            "possible": int(rep.get("possible") or 0),
            "direct_media": int(rep.get("direct_media") or 0),
            "pages": int(rep.get("pages") or 0),
            "domains": sorted((d["domain"], d["n"]) for d in (rep.get("domains") or [])),
            "aliases": sorted(rep.get("aliases") or []),
            "cse_sites": sorted(s["domain"] for s in (rep.get("cse_sites") or [])),
            "gallery_count": len(final_assets.get("gallery") or []),
            "gimages_count": len(final_assets.get("gimages") or []),
            "scan_rc": (final_state.get("scan") or {}).get("rc"),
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
            "scan_rc": output_sig["scan_rc"],
            "scan_lines_tail": ((final_state.get("scan") or {}).get("lines") or [])[-20:],
            "analysis": analysis,
            "output": output_sig,
        }
    finally:
        signal.signal(signal.SIGTERM, old_sigterm)
        signal.signal(signal.SIGINT, old_sigint)
        if slug and proc.poll() is None:
            try:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/scan/cancel?job={slug}", data=b"", method="POST"),
                    timeout=1.5,
                )
            except Exception:
                pass
        kill_recorded_pgrps(pids_file, [proc.pid])
        if proc.poll() is None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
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


def _peak_concurrency(intervals: list[tuple[float, float]]) -> int:
    events = []
    for a, b in intervals:
        events.append((a, 1))
        events.append((max(a, b), -1))
    # Process completions (-1) before new starts (+1) at identical timestamps
    events.sort(key=lambda x: (x[0], x[1]))
    cur = peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def _proc_label(p: dict) -> str:
    argv = p.get("argv") or []
    label = p["step"]
    if label == "leak_crawler.py":
        return "leak_crawler(partial)" if "--fast" in argv else "leak_crawler(full)"
    if label == "pipeline_steps.py":
        only = ""
        if "--only" in argv:
            i = argv.index("--only")
            if i + 1 < len(argv):
                only = argv[i + 1]
        return f"pipeline_steps({only}{',partial' if '--partial-crawl' in argv else ''})"
    return label


def analyze_trace(reqs: list[dict], procs: list[dict], t_start: float, t_end: float) -> dict:
    pid_to_label = {p["pid"]: _proc_label(p) for p in procs}

    by_step = defaultdict(lambda: {"calls": 0, "wait_sum_s": 0.0, "bytes": 0, "reused": 0, "hosts": set(), "intervals": []})
    by_host = Counter()
    by_step_host = defaultdict(list)  # (step_label, host) -> [(t0, t1, is_redir), ...]
    url_steps = defaultdict(list)
    cse_calls = 0
    hanging_calls = 0
    status_429_calls = 0

    for r in reqs:
        step = pid_to_label.get(r["pid"], r["step"])
        st = by_step[step]
        st["calls"] += 1
        st["wait_sum_s"] += r["wait"]
        st["bytes"] += r["bytes"]
        if r["reused"]:
            st["reused"] += 1
        if r.get("hanging"):
            hanging_calls += 1
        if r["status"] == 429:
            status_429_calls += 1
        st["hosts"].add(r["host"])
        iv = (max(t_start, r["t0"]), min(t_end, max(r["t0"], r["t1"])))
        st["intervals"].append(iv)
        by_host[r["host"]] += 1
        by_step_host[(step, r["host"])].append((r["t0"], max(r["t0"], r["t1"]), bool(r.get("redirect_follow"))))
        url_steps[r["url"]].append(step)
        if r["host"] in ("www.googleapis.com", "googleapis.com"):
            cse_calls += 1

    step_host_stats = {}
    for (step, host), recs in sorted(by_step_host.items()):
        ivs = [(a, b) for a, b, _ in recs]
        starts = sorted(a for a, _, is_r in recs if not is_r)
        gaps = [starts[i] - starts[i - 1] for i in range(1, len(starts))]
        peak10 = max((sum(1 for y in starts if x <= y < x + 10.0) for x in starts), default=0)
        step_host_stats[f"{step}|{host}"] = {
            "step": step,
            "host": host,
            "calls": len(ivs),
            "min_gap_s": round(min(gaps), 4) if gaps else None,
            "max_conc": _peak_concurrency(ivs),
            "peak_10s": peak10,
        }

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

    proc_summary = []
    total_user_cpu = 0.0
    total_sys_cpu = 0.0
    for p in sorted(procs, key=lambda x: x["t0"]):
        if p["step"] == "live_stream_site.py":
            continue
        dur = round(p["t1"] - p["t0"], 3)
        total_user_cpu += p["user_cpu"]
        total_sys_cpu += p["sys_cpu"]
        proc_summary.append({
            "label": _proc_label(p),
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

    all_http_union = _union_s([(max(t_start, r["t0"]), min(t_end, max(r["t0"], r["t1"]))) for r in reqs])
    return {
        "total_calls": len(reqs),
        "unique_urls": len(url_steps),
        "cse_calls": cse_calls,
        "hanging_calls": hanging_calls,
        "status_429_calls": status_429_calls,
        "reused_conns": sum(1 for r in reqs if r["reused"]),
        "repeat_fetches_total": repeat_total,
        "repeat_cross_step": repeat_cross_step,
        "repeat_same_step": repeat_same_step,
        "top_repeat_patterns": [[list(k), v] for k, v in repeat_pairs.most_common(12)],
        "top_repeated_urls": top_repeated[:15],
        "by_step": step_table,
        "by_host_top20": by_host.most_common(20),
        "by_host_all": dict(by_host),
        "step_host_stats": step_host_stats,
        "http_active_union_s": all_http_union,
        "subprocess_count": len(proc_summary),
        "total_child_user_cpu_s": round(total_user_cpu, 3),
        "total_child_sys_cpu_s": round(total_sys_cpu, 3),
        "subprocesses": proc_summary,
    }


def diff_outputs(base_out: dict, pr_out: dict) -> list[str]:
    diffs = []
    scalar_keys = (
        "total", "likely", "possible", "direct_media", "pages",
        "gallery_count", "gimages_count", "scan_rc",
    )
    for k in scalar_keys:
        if base_out.get(k) != pr_out.get(k):
            diffs.append(f"{k}: base={base_out.get(k)} != pr={pr_out.get(k)}")
    list_keys = ("export_likely", "export_possible", "export_media", "links_all", "domains", "aliases", "cse_sites")
    for k in list_keys:
        if base_out.get(k) != pr_out.get(k):
            sb, sp = set(map(str, base_out.get(k) or [])), set(map(str, pr_out.get(k) or []))
            diffs.append(f"{k}: base={len(base_out.get(k) or [])} pr={len(pr_out.get(k) or [])} missing={len(sb-sp)} extra={len(sp-sb)}")
    return diffs


def check_host_caps(base_runs: list[dict], pr_runs: list[dict]) -> list[str]:
    """Compare per-host call counts, max concurrency, and min request gap across EVERY run."""
    violations = []

    # Aggregate permissive baseline envelopes across all base runs
    base_host_max_calls: dict[str, int] = {}
    base_sh_max_conc: dict[str, int] = {}
    base_step_max_conc: dict[str, int] = {}
    base_sh_min_gap: dict[str, float] = {}
    base_sh_peak10: dict[str, int] = {}
    for br in base_runs:
        a = br["analysis"]
        for h, n in a["by_host_all"].items():
            base_host_max_calls[h] = max(base_host_max_calls.get(h, 0), n)
        for key, st in a["step_host_stats"].items():
            step = st["step"]
            base_sh_max_conc[key] = max(base_sh_max_conc.get(key, 0), st["max_conc"])
            base_step_max_conc[step] = max(base_step_max_conc.get(step, 0), st["max_conc"])
            if "peak_10s" in st:
                base_sh_peak10[key] = max(base_sh_peak10.get(key, 0), st["peak_10s"])
            if st["min_gap_s"] is not None:
                prev = base_sh_min_gap.get(key)
                base_sh_min_gap[key] = st["min_gap_s"] if prev is None else min(prev, st["min_gap_s"])

    for idx, pr in enumerate(pr_runs, 1):
        a = pr["analysis"]
        # 1) Total calls per host
        for h, n_pr in a["by_host_all"].items():
            n_base = base_host_max_calls.get(h, 0)
            if n_pr > n_base:
                violations.append(f"run#{idx} calls {h}: base<={n_base} pr={n_pr} (+{n_pr - n_base})")
        # 2) Per-(step, host) max concurrency, 10s peak rate, and smallest gap across ALL steps
        for key, st in a["step_host_stats"].items():
            step, host = st["step"], st["host"]
            if host in ("www.googleapis.com", "googleapis.com", "encrypted-tbn0.gstatic.com", "www.google.com"):
                continue
            b_conc = base_sh_max_conc.get(key)
            if step == "leak_crawler(full)":
                cap_conc = b_conc if b_conc is not None else 1
            else:
                # Multi-worker steps (scanner/gallery/title-harvest) vary 2..3 or 3..4 per host on main
                # by thread scheduling; compare against the step's baseline ceiling across hosts.
                step_cap = base_step_max_conc.get(step)
                cap_conc = max(b_conc or 0, step_cap or 0) if (b_conc is not None or step_cap is not None) else None
            if cap_conc is not None and st["max_conc"] > cap_conc:
                violations.append(f"run#{idx} conc {step}|{host}: base<={cap_conc} pr={st['max_conc']}")
            b_p10 = base_sh_peak10.get(key)
            if b_p10 is not None and st.get("peak_10s", 0) > b_p10 + 1:
                violations.append(f"run#{idx} peak10s {step}|{host}: base<={b_p10} pr={st['peak_10s']}")
            b_gap = base_sh_min_gap.get(key)
            if st["min_gap_s"] is None:
                continue
            if step == "leak_crawler(full)":
                floor = min((b_gap - 0.06) if b_gap is not None else 0.34, 0.34)
                if b_gap is None or b_gap >= 0.30:
                    if st["min_gap_s"] < floor:
                        violations.append(
                            f"run#{idx} gap {step}|{host}: base>={b_gap}s pr={st['min_gap_s']}s (< {floor:.2f}s)"
                        )
            elif b_gap is not None and b_gap >= 0.15:
                # Allow handshake-savings margin (keepalive saves ~35ms/req) + OS jitter,
                # while catching any real rate/throttle removal across every step.
                floor = min(b_gap - 0.08, b_gap * 0.75)
                if st["min_gap_s"] < floor:
                    violations.append(
                        f"run#{idx} gap {step}|{host}: base>={b_gap}s pr={st['min_gap_s']}s (< {floor:.2f}s)"
                    )
    return violations


def validate_comparison(base_runs: list[dict], pr_runs: list[dict]) -> dict:
    failures: list[str] = []
    # Check base internal consistency + rc + count_dropped + cse_calls
    ref = base_runs[0]["output"]
    for i, r in enumerate(base_runs, 1):
        if r["scan_rc"] != 0:
            failures.append(f"base#{i} rc={r['scan_rc']}")
        if r["analysis"]["cse_calls"] > 23:
            failures.append(f"base#{i} cse_calls={r['analysis']['cse_calls']} > 23")
        if i > 1:
            d = diff_outputs(ref, r["output"])
            if d:
                failures.append(f"base#{i} vs base#1 diff: {d}")

    for i, r in enumerate(pr_runs, 1):
        if r["scan_rc"] != 0:
            failures.append(f"pr#{i} rc={r['scan_rc']}")
        if r["count_dropped"]:
            failures.append(f"pr#{i} count_dropped={r['drop_details']}")
        if r["analysis"]["cse_calls"] > 23:
            failures.append(f"pr#{i} cse_calls={r['analysis']['cse_calls']} > 23")
        d = diff_outputs(ref, r["output"])
        if d:
            failures.append(f"pr#{i} vs base#1 diff: {d}")

    host_viols = check_host_caps(base_runs, pr_runs)
    for v in host_viols:
        failures.append(f"host_cap: {v}")

    b_fl = [r["first_leak_s"] for r in base_runs if r["first_leak_s"] is not None]
    p_fl = [r["first_leak_s"] for r in pr_runs if r["first_leak_s"] is not None]
    if len(p_fl) < len(pr_runs) and b_fl:
        failures.append("first_leak missing in a PR run")
    elif b_fl and p_fl and statistics.median(p_fl) > statistics.median(b_fl) + 0.5:
        failures.append(f"first_leak regressed: base={statistics.median(b_fl):.2f}s pr={statistics.median(p_fl):.2f}s")

    return {"failures": failures, "host_violations": host_viols}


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
          f"reused_conns={a['reused_conns']} hanging={a['hanging_calls']} 429s={a['status_429_calls']} "
          f"repeat_fetches={a['repeat_fetches_total']} (cross={a['repeat_cross_step']}, same={a['repeat_same_step']})")
    print(f"subprocesses={a['subprocess_count']} child_cpu={a['total_child_user_cpu_s']}u+{a['total_child_sys_cpu_s']}s "
          f"http_active_union={a['http_active_union_s']}s")
    print("\n-- HTTP by step --")
    for step, st in a["by_step"].items():
        print(f"  {step:26s} calls={st['calls']:4d} hosts={st['unique_hosts']:3d} "
              f"wait_sum={st['wait_sum_s']:6.2f}s wait_union={st['wait_union_s']:5.2f}s reused={st['reused_conns']:4d}")
    print("\n-- Top repeated URL patterns (cross-step) --")
    for pat, cnt in a["top_repeat_patterns"][:8]:
        print(f"  {cnt:4d}x  {' -> '.join(pat)}")
    print("\n-- Subprocess timeline --")
    for p in a["subprocesses"]:
        print(f"  [{p['rel_start_s']:6.2f}s -> {p['rel_end_s']:6.2f}s] ({p['wall_s']:5.2f}s, "
              f"cpu={p['user_cpu']+p['sys_cpu']:4.2f}s) {p['label']}")


def _interleaved_order(base_dir: pathlib.Path, pr_dir: pathlib.Path, runs_per_side: int) -> list[tuple[str, pathlib.Path]]:
    order: list[tuple[str, pathlib.Path]] = []
    # Pair ABBA blocks for symmetry; if odd runs_per_side, finish with AB
    pairs = runs_per_side // 2
    for _ in range(pairs):
        order.extend([("base", base_dir), ("pr", pr_dir), ("pr", pr_dir), ("base", base_dir)])
    if runs_per_side % 2:
        order.extend([("base", base_dir), ("pr", pr_dir)])
    return order


def run_compare_scenario(
    label: str,
    base_dir: pathlib.Path,
    pr_dir: pathlib.Path,
    runs_per_side: int,
    no_cse: bool,
    new_conn_delay: float,
    no_cf503: bool,
) -> dict:
    order = _interleaved_order(base_dir, pr_dir, runs_per_side)
    runs = {"base": [], "pr": []}
    print(f"\n================ SCENARIO: {label} ({len(order)} interleaved runs) ================", flush=True)
    for idx, (tag, path) in enumerate(order, 1):
        print(f"\n>>> [{label}] Run {idx}/{len(order)} [{tag}] ({path}) ...", flush=True)
        res = run_one_scan(path, no_cse=no_cse, new_conn_delay=new_conn_delay, no_cf503=no_cf503)
        runs[tag].append(res)
        print(
            f"    wall={res['wall_s']}s first_leak={res['first_leak_s']}s rc={res['scan_rc']} "
            f"calls={res['analysis']['total_calls']} repeats={res['analysis']['repeat_fetches_total']} "
            f"429s={res['analysis']['status_429_calls']} "
            f"total={res['output']['total']} likely={res['output']['export_likely_count']}({res['output']['export_likely_sha']}) "
            f"gal={res['output']['gallery_count']} gimg={res['output']['gimages_count']} dropped={res['count_dropped']}",
            flush=True,
        )

    b_walls = [r["wall_s"] for r in runs["base"]]
    p_walls = [r["wall_s"] for r in runs["pr"]]
    b_fl = [r["first_leak_s"] for r in runs["base"] if r["first_leak_s"] is not None]
    p_fl = [r["first_leak_s"] for r in runs["pr"] if r["first_leak_s"] is not None]
    b_med, b_max = statistics.median(b_walls), max(b_walls)
    p_med, p_max = statistics.median(p_walls), max(p_walls)
    verdict = validate_comparison(runs["base"], runs["pr"])

    print(f"\n=== INTERLEAVED COMPARISON [{label}] ===")
    print(f"base wall: median={b_med:.2f}s worst={b_max:.2f}s {b_walls}")
    print(f"pr   wall: median={p_med:.2f}s worst={p_max:.2f}s {p_walls}  "
          f"({(1 - p_med / b_med) * 100:+.1f}% saved, {b_med - p_med:+.2f}s)")
    if b_fl and p_fl:
        print(f"base first_leak: median={statistics.median(b_fl):.2f}s worst={max(b_fl):.2f}s  "
              f"pr first_leak: median={statistics.median(p_fl):.2f}s worst={max(p_fl):.2f}s")
    print(f"calls: base={[r['analysis']['total_calls'] for r in runs['base']]} -> "
          f"pr={[r['analysis']['total_calls'] for r in runs['pr']]}")
    print(f"cse_calls: base={[r['analysis']['cse_calls'] for r in runs['base']]} "
          f"pr={[r['analysis']['cse_calls'] for r in runs['pr']]}")
    print(f"failures: {verdict['failures'] or 'NONE (100% identical & within all caps)'}")
    return {
        "label": label,
        "no_cf503": no_cf503,
        "base": runs["base"],
        "pr": runs["pr"],
        "base_median_s": round(b_med, 3),
        "base_worst_s": round(b_max, 3),
        "pr_median_s": round(p_med, 3),
        "pr_worst_s": round(p_max, 3),
        "saved_pct": round((1 - p_med / b_med) * 100, 2),
        "failures": verdict["failures"],
        "host_violations": verdict["host_violations"],
    }


def main():
    ap = argparse.ArgumentParser(description="Benchmark & profile one full ultra/ scan on a local stub.")
    ap.add_argument("--ultra-dir", default=str(ROOT / "ultra"))
    ap.add_argument("--compare", nargs=2, metavar=("BASE_ULTRA", "PR_ULTRA"),
                    help="Interleaved comparison (ABBA blocks) with full output & rate validation.")
    ap.add_argument("--runs", type=int, default=2,
                    help="Runs per side in --compare mode (default 2 -> base, pr, pr, base).")
    ap.add_argument("--scenario", choices=["both", "with_cf503", "no_cf503"], default="both",
                    help="In --compare mode: report both with and without permanent-503 hosts (default: both).")
    ap.add_argument("--no-cse", action="store_true")
    ap.add_argument("--no-cf503", action="store_true",
                    help="Single-run mode: replace permanent CF-503 hosts with fast 404s.")
    ap.add_argument("--new-conn-delay", type=float, default=0.035)
    ap.add_argument("--out", default="", help="Optional JSON path to save full trace summary.")
    args = ap.parse_args()

    try:
        if args.compare:
            base_dir, pr_dir = pathlib.Path(args.compare[0]), pathlib.Path(args.compare[1])
            scenarios = (
                [("with_cf503", False), ("no_cf503", True)]
                if args.scenario == "both"
                else [(args.scenario, args.scenario == "no_cf503")]
            )
            results = {}
            all_failures = []
            for label, no_cf in scenarios:
                sres = run_compare_scenario(
                    label, base_dir, pr_dir, max(1, args.runs),
                    args.no_cse, args.new_conn_delay, no_cf,
                )
                results[label] = sres
                all_failures.extend(f"[{label}] {f}" for f in sres["failures"])
            if args.out:
                pathlib.Path(args.out).write_text(json.dumps(results, indent=2), encoding="utf-8")
            if all_failures:
                print("\nFAILED VALIDATION:", file=sys.stderr)
                for f in all_failures:
                    print("  -", f, file=sys.stderr)
                sys.exit(1)
            return

        res = run_one_scan(
            pathlib.Path(args.ultra_dir),
            no_cse=args.no_cse,
            new_conn_delay=args.new_conn_delay,
            no_cf503=args.no_cf503,
        )
        print_report(res)
        if args.out:
            pathlib.Path(args.out).write_text(json.dumps(res, indent=2), encoding="utf-8")
        if res["scan_rc"] != 0 or res["count_dropped"] or res["analysis"]["cse_calls"] > 23:
            sys.exit(1)
    except _BenchTerminated as e:
        print(f"\nBench terminated cleanly ({e}).", file=sys.stderr)
        sys.exit(143)


if __name__ == "__main__":
    main()
