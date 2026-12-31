#!/usr/bin/env python3
"""Repeatable real-time runtime benchmark & failure-case suite for ultra/ (NRT).

Reuses tools/ultra_bench_common.py, tools/bench_ultra.py, and tools/bench_ultra_bytes.py.
Loopback-only (127.0.0.1), synthetic fixtures only (janedoee / *.example), no .env.

Scenarios:
  - burst_50ps:      50 leaks/s streaming scan (desktop + phone 4x CPU / Fast 4G)
                     + mid-stream unchanged ticks + new-leak visibility latency
  - whale_stream:    whale-sized scan (8k -> 10k links, 60 hosts, 40 gallery, 36 CSE)
                     streaming bursts with an expanded domain group
  - sse_reconnect:   SSE dropped and resumed mid-burst (bytes, resent snapshot/assets, lost events)
  - viewers_20:      20 concurrent viewers (1 browser + 19 gzipped SSE clients) on one whale scan
  - idle_finished:   60 s idle on a finished whale report (desktop + phone)
                     + finished --prefix report notices a new scan in #sessionssec
  - hidden_finished: 60 s with the tab hidden on a finished whale report
  - failure_cases:   5 end-to-end parity checks vs fresh page load:
                     (1) SSE drop+resume mid-burst, (2) server restart during scan,
                     (3) tab hidden during scan & shown after end, (4) late joiner,
                     (5) second scan started from another tab

Usage (on jaka, inside suite-slot):
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_rt.py --runs 1
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_rt.py --compare-ultra base-ultra --runs 2
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import gzip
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
import zlib

_TOOLS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from ultra_bench_common import (
    ROOT,
    SITECUSTOMIZE_SRC,
    copy_ultra_tree,
    diff_outputs,
    free_port,
    make_synthetic_jpeg,
    output_fingerprint,
    start_ultra_server as _start_ultra_server_common,
    stop_ultra_server as stop_proc,
    write_sitecustomize,
)
from bench_ultra import (
    FAST4G,
    ULTRA_SRC,
    VIEWPORTS,
    populate_demo_and_whale,
    read_loadavg,
    start_stub_server,
    write_stub_detection_map,
)
from bench_ultra_bytes import (
    WireMeterProxy,
    _norm_route,
    _parse_sse_frames,
    _summarize_records,
)


# ---------------------------------------------------------------------------
# Server-side counter instrumentation (loaded ONLY in bench temp shim_dir)
# ---------------------------------------------------------------------------
RT_SHIM_EXTRA = r'''
_RT_STATS_PATH = os.environ.get("ULTRA_RT_STATS_PATH") or ""
if _RT_STATS_PATH:
    import builtins as _bi
    import signal as _sig
    import threading as _th

    _rt_lock = _th.Lock()
    _rt_counts = {
        "crawl_file_opens": 0,
        "mega_file_opens": 0,
        "load_crawl_calls": 0,
        "build_report_live_calls": 0,
        "stream_new_media_calls": 0,
        "hub_snapshot_calls": 0,
        "hub_set_report_calls": 0,
    }

    def _rt_inc(key, n=1):
        with _rt_lock:
            _rt_counts[key] = _rt_counts.get(key, 0) + n

    _orig_open = _bi.open

    def _rt_open(file, *args, **kwargs):
        try:
            mode = args[0] if args else kwargs.get("mode", "r")
            if isinstance(mode, str) and "r" in mode and "w" not in mode and "a" not in mode:
                p = os.fspath(file)
                if isinstance(p, bytes):
                    p = p.decode("utf-8", "replace")
                if p.endswith(".crawl.json") or p.endswith(".crawl.clean.json"):
                    _rt_inc("crawl_file_opens")
                elif p.endswith(".mega.json"):
                    _rt_inc("mega_file_opens")
        except Exception:
            pass
        return _orig_open(file, *args, **kwargs)

    _bi.open = _rt_open

    def _rt_dump(*_a):
        try:
            with _rt_lock:
                snap = dict(_rt_counts)
            tmp = _RT_STATS_PATH + f".tmp.{os.getpid()}"
            with _orig_open(tmp, "w", encoding="utf-8") as fh:
                json.dump(snap, fh)
            os.replace(tmp, _RT_STATS_PATH)
        except Exception:
            pass

    if hasattr(_sig, "SIGUSR1"):
        try:
            _sig.signal(_sig.SIGUSR1, _rt_dump)
        except Exception:
            pass
    atexit.register(_rt_dump)

    def _rt_patch_lss(mod):
        if getattr(mod, "_rt_hooked", False):
            return
        mod._rt_hooked = True

        def _wrap_fn(obj, name, counter_key):
            fn = getattr(obj, name, None)
            if fn is None:
                return
            def _wrapped(*a, **kw):
                _rt_inc(counter_key)
                return fn(*a, **kw)
            setattr(obj, name, _wrapped)

        _wrap_fn(mod, "load_crawl", "load_crawl_calls")
        _wrap_fn(mod, "build_report_live", "build_report_live_calls")
        _wrap_fn(mod, "_stream_new_media", "stream_new_media_calls")
        if hasattr(mod, "Hub"):
            _wrap_fn(mod.Hub, "snapshot", "hub_snapshot_calls")
            _wrap_fn(mod.Hub, "set_report", "hub_set_report_calls")

    _rt_orig_imp = _bi.__import__

    def _rt_imp(name, globals=None, locals=None, fromlist=(), level=0):
        mod = _rt_orig_imp(name, globals, locals, fromlist, level)
        if name == "live_stream_site":
            _rt_patch_lss(mod)
        return mod

    _bi.__import__ = _rt_imp

    # When live_stream_site.py runs as __main__, patch after full module load (main defined)
    if os.path.basename(sys.argv[0] if sys.argv else "") == "live_stream_site.py":
        def _hook_main():
            for _ in range(200):
                m = sys.modules.get("__main__")
                if m is not None and hasattr(m, "main") and hasattr(m, "_stream_new_media"):
                    _rt_patch_lss(m)
                    return
                time.sleep(0.01)
        _th.Thread(target=_hook_main, daemon=True).start()
'''


def write_rt_sitecustomize(shim_dir: pathlib.Path, bin_dir: pathlib.Path | None = None) -> None:
    write_sitecustomize(shim_dir, bin_dir=bin_dir)
    p = shim_dir / "sitecustomize.py"
    p.write_text(p.read_text(encoding="utf-8") + "\n" + RT_SHIM_EXTRA, encoding="utf-8")


def _proc_cpu_ms(pid: int) -> float:
    """Kernel-measured process CPU time (user + sys) in ms via /proc/<pid>/stat on Linux."""
    try:
        txt = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rest = txt.rsplit(")", 1)[1].split()
        utime = int(rest[11])
        stime = int(rest[12])
        hz = os.sysconf("SC_CLK_TCK")
        return round((utime + stime) * 1000.0 / hz, 2)
    except Exception:
        return 0.0


def _read_rt_stats(pid: int, stats_path: pathlib.Path) -> dict:
    """Trigger SIGUSR1 dump and return server internal counters."""
    before_mt = stats_path.stat().st_mtime_ns if stats_path.exists() else 0
    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError:
        pass
    for _ in range(40):
        if stats_path.exists():
            st = stats_path.stat()
            if st.st_mtime_ns != before_mt or before_mt == 0:
                try:
                    return json.loads(stats_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
        time.sleep(0.015)
    if stats_path.exists():
        try:
            return json.loads(stats_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _diff_stats(a: dict, b: dict) -> dict:
    keys = set(a) | set(b)
    return {k: int(b.get(k, 0)) - int(a.get(k, 0)) for k in sorted(keys)}


# ---------------------------------------------------------------------------
# Cuttable loopback WireMeterProxy (supports mid-burst SSE drops & retargeting)
# ---------------------------------------------------------------------------
class CuttableWireProxy(WireMeterProxy):
    """Extends WireMeterProxy with active SSE socket cutting and upstream port retargeting."""

    def __init__(self, target_host: str, target_port: int):
        self._live_sse: list[tuple[str, socket.socket, socket.socket]] = []
        super().__init__(target_host, target_port)

    def set_target(self, host: str, port: int) -> None:
        with self._lock:
            self.target_host = host
            self.target_port = port

    def drop_sse(self, route_prefix: str = "/api/") -> int:
        dropped = 0
        with self._lock:
            keep = []
            for route, cs, us in self._live_sse:
                if route.startswith(route_prefix):
                    for s in (cs, us):
                        try:
                            s.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        try:
                            s.close()
                        except OSError:
                            pass
                    dropped += 1
                else:
                    keep.append((route, cs, us))
            self._live_sse = keep
        return dropped

    def _handle_conn(self, csock: socket.socket) -> None:
        usock = None
        cbuf = b""
        ubuf = b""
        sse_entry = None
        try:
            csock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                thost, tport = self.target_host, self.target_port
            usock = socket.create_connection((thost, tport), timeout=15)
            usock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            while not self._stop.is_set():
                req_hdr, cbuf = self._recv_until(csock, b"\r\n\r\n", cbuf)
                if req_hdr is None:
                    break
                req_line, req_hdrs = self._parse_headers(req_hdr)
                parts = req_line.split(" ", 2)
                if len(parts) < 2:
                    break
                method, full_path = parts[0], parts[1]
                clen = int(req_hdrs.get("content-length") or "0")
                req_body = b""
                if clen > 0:
                    while len(cbuf) < clen:
                        chunk = csock.recv(min(65536, clen - len(cbuf)))
                        if not chunk:
                            break
                        cbuf += chunk
                    req_body = cbuf[:clen]
                    cbuf = cbuf[clen:]

                out_lines = [req_line]
                for ln in req_hdr.decode("latin1").split("\r\n")[1:]:
                    if not ln:
                        continue
                    if ln.lower().startswith("host:"):
                        out_lines.append(f"Host: {thost}:{tport}")
                    else:
                        out_lines.append(ln)
                usock.sendall(("\r\n".join(out_lines) + "\r\n\r\n").encode("latin1") + req_body)

                resp_hdr, ubuf = self._recv_until(usock, b"\r\n\r\n", ubuf)
                if resp_hdr is None:
                    break
                status_line, resp_hdrs = self._parse_headers(resp_hdr)
                sparts = status_line.split(" ", 2)
                status = int(sparts[1]) if len(sparts) >= 2 and sparts[1].isdigit() else 0
                ctype = (resp_hdrs.get("content-type") or "").split(";")[0].strip().lower()
                enc = (resp_hdrs.get("content-encoding") or "identity").lower()
                te = (resp_hdrs.get("transfer-encoding") or "").lower()
                resp_clen_s = resp_hdrs.get("content-length")
                resp_clen = int(resp_clen_s) if resp_clen_s and resp_clen_s.isdigit() else None
                conn_close = (
                    "close" in (resp_hdrs.get("connection") or "").lower()
                    or "close" in (req_hdrs.get("connection") or "").lower()
                )
                route = _norm_route(full_path)

                with self._lock:
                    cur_epoch = self._epoch
                rec = {
                    "ts": round(time.monotonic() - self._t0, 3),
                    "epoch": cur_epoch,
                    "method": method,
                    "route": route,
                    "full_path": full_path,
                    "last_event_id": req_hdrs.get("last-event-id", ""),
                    "status": status,
                    "ctype": ctype,
                    "encoding": enc,
                    "cache_control": resp_hdrs.get("cache-control", ""),
                    "etag": resp_hdrs.get("etag", ""),
                    "wire_hdr_bytes": len(resp_hdr),
                    "wire_body_bytes": 0,
                    "raw_body_bytes": 0,
                    "sse_events": [],
                    "html_parts": None,
                }
                self._add_record(rec)
                csock.sendall(resp_hdr)

                if method == "HEAD" or status in (204, 304) or (100 <= status < 200):
                    if conn_close:
                        break
                    continue

                is_sse = (ctype == "text/event-stream")
                if is_sse:
                    sse_entry = (route, csock, usock)
                    with self._lock:
                        self._live_sse.append(sse_entry)
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if enc == "gzip" else None
                sse_buf = b""

                def _feed(chunk: bytes) -> None:
                    nonlocal sse_buf
                    if not chunk:
                        return
                    dec = decomp.decompress(chunk) if decomp is not None else chunk
                    with self._lock:
                        ep_now = self._epoch
                        rec["wire_body_bytes"] += len(chunk)
                        rec["raw_body_bytes"] += len(dec)
                        if is_sse:
                            sse_buf += dec
                            frames, sse_buf = _parse_sse_frames(sse_buf)
                            if frames:
                                tot_raw = sum(rb for _, rb in frames) or 1
                                for ev_name, rb in frames:
                                    rec["sse_events"].append({
                                        "epoch": ep_now,
                                        "event": ev_name,
                                        "raw_bytes": rb,
                                        "wire_bytes": round(len(chunk) * rb / tot_raw),
                                        "ts": round(time.monotonic() - self._t0, 3),
                                    })
                            elif len(chunk) > 0:
                                rec["sse_events"].append({
                                    "epoch": ep_now,
                                    "event": "_frag",
                                    "raw_bytes": len(dec),
                                    "wire_bytes": len(chunk),
                                    "ts": round(time.monotonic() - self._t0, 3),
                                })

                if "chunked" in te:
                    while True:
                        sz_line, ubuf = self._recv_until(usock, b"\r\n", ubuf)
                        if sz_line is None:
                            conn_close = True
                            break
                        csock.sendall(sz_line)
                        sz = int(sz_line.split(b";", 1)[0].strip(), 16)
                        if sz == 0:
                            end_chunk, ubuf = self._recv_until(usock, b"\r\n", ubuf)
                            if end_chunk:
                                csock.sendall(end_chunk)
                            break
                        need = sz + 2
                        while len(ubuf) < need:
                            c = usock.recv(min(65536, need - len(ubuf)))
                            if not c:
                                conn_close = True
                                break
                            ubuf += c
                        data = ubuf[:sz]
                        crlf = ubuf[sz:sz + 2]
                        ubuf = ubuf[sz + 2:]
                        csock.sendall(data + crlf)
                        _feed(data)
                elif resp_clen is not None:
                    rem = resp_clen
                    if ubuf:
                        take = ubuf[:rem]
                        ubuf = ubuf[len(take):]
                        rem -= len(take)
                        csock.sendall(take)
                        _feed(take)
                    while rem > 0:
                        c = usock.recv(min(65536, rem))
                        if not c:
                            conn_close = True
                            break
                        rem -= len(c)
                        csock.sendall(c)
                        _feed(c)
                else:
                    if ubuf:
                        csock.sendall(ubuf)
                        _feed(ubuf)
                        ubuf = b""
                    usock.settimeout(0.5)
                    csock.settimeout(0.05)
                    while not self._stop.is_set():
                        try:
                            rdy, _, _ = select.select([usock, csock], [], [], 0.25)
                        except (OSError, ValueError):
                            break
                        if csock in rdy:
                            try:
                                peek = csock.recv(1, socket.MSG_PEEK)
                                if not peek:
                                    break
                            except OSError:
                                break
                        if usock in rdy:
                            try:
                                c = usock.recv(65536)
                            except OSError:
                                break
                            if not c:
                                break
                            try:
                                csock.sendall(c)
                            except OSError:
                                break
                            _feed(c)
                    conn_close = True

                if decomp is not None:
                    try:
                        tail = decomp.flush()
                        if tail:
                            with self._lock:
                                rec["raw_body_bytes"] += len(tail)
                    except Exception:
                        pass
                if conn_close:
                    break
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            if sse_entry is not None:
                with self._lock:
                    if sse_entry in self._live_sse:
                        self._live_sse.remove(sse_entry)
            for s in (csock, usock):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


# ---------------------------------------------------------------------------
# Deterministic synthetic pipeline_steps.py (ONLY copied into bench temp dirs)
# Drives the REAL ultra/live_stream_site.py ScanJob + producer_session + SSE!
# ---------------------------------------------------------------------------
SYNTH_PIPELINE_SRC = r'''#!/usr/bin/env python3
"""Synthetic deterministic burst pipeline for NRT runtime benchmarks (loopback-only)."""
import base64
import json
import os
import pathlib
import sys
import time


def _arg(flag, default=""):
    try:
        i = sys.argv.index(flag)
        return sys.argv[i + 1]
    except (ValueError, IndexError):
        return default


def _atomic_write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _build_records(hosts, counts, handle):
    recs = []
    for hi, (dom, n) in enumerate(zip(hosts, counts)):
        if n <= 0:
            continue
        n_pages = (n // 4) if n >= 4 else (1 if n >= 2 else 0)
        n_media = n - n_pages
        pages = [f"https://{dom}/models/{handle}/{p + 1}/" for p in range(n_pages)]
        media = [f"https://{dom}/media/{handle}-h{hi:02d}-m{m:04d}.jpg" for m in range(n_media)]
        recs.append({"domain": dom, "pages": pages, "media": media})
    return recs


def _write_cse(here: pathlib.Path, prefix: str, handle: str, hosts: list, n_thumbs: int, asset_cache: pathlib.Path):
    img_meta = []
    images = []
    for i in range(n_thumbs):
        p = asset_cache / f"cse_v2_{i:02d}.jpg"
        if not p.exists():
            p = asset_cache / "stub_media_0.jpg"
        b64 = "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode("ascii")
        dom = hosts[i % len(hosts)]
        img_meta.append({"data": b64, "host": dom, "title": f"{handle} leaked gallery #{i + 1} - {dom}"})
        images.append(b64)
    cse_obj = {
        "google_total": "42800",
        "n_sites": len(hosts),
        "n_results": len(img_meta),
        "images": images,
        "img_meta": img_meta,
        "sites": [{"domain": hosts[i], "url": f"https://{hosts[i]}/models/{handle}/", "occ": 100 - i}
                  for i in range(min(40, len(hosts)))],
        "top_leaks": [f"https://{hosts[i]}/models/{handle}/1/" for i in range(min(12, len(hosts)))],
        "query": f'"{handle}" leaks',
    }
    _atomic_write(here / f"{prefix}.cse.json", json.dumps(cse_obj))


def _write_gallery_and_export(here: pathlib.Path, prefix: str, recs: list, n_gallery: int, asset_cache: pathlib.Path):
    gdir = here / f"{prefix}_gallery_imgs"
    gdir.mkdir(parents=True, exist_ok=True)
    gal_lines = []
    for i, r in enumerate(recs[:n_gallery]):
        dom = r["domain"]
        fn = f"{dom.replace('.', '-')}.jpg"
        src = asset_cache / f"gal_{i % 40:02d}.jpg"
        if not src.exists():
            src = asset_cache / "stub_media_0.jpg"
        dst = gdir / fn
        if not dst.exists():
            dst.write_bytes(src.read_bytes())
        gal_lines.append(f"{prefix}_gallery_imgs/{fn}|{dom}")
    if gal_lines:
        _atomic_write(here / f"{prefix}_gallery.txt", "\n".join(gal_lines) + "\n")

    exdir = here / "exports" / f"{prefix}_latest"
    exdir.mkdir(parents=True, exist_ok=True)
    meta_lines = []
    dm_lines = []
    for r in recs:
        dom = r["domain"]
        for idx, u in enumerate(r["pages"]):
            bkt = "LIKELY" if (idx % 7 != 0) else "POSSIBLE"
            meta_lines.append(json.dumps({"url": u, "domain": dom, "bucket": bkt}))
        for idx, u in enumerate(r["media"]):
            bkt = "LIKELY" if (idx % 10 != 0) else "POSSIBLE"
            meta_lines.append(json.dumps({"url": u, "domain": dom, "bucket": bkt}))
            dm_lines.append(u)
    _atomic_write(exdir / "metadata.jsonl", "\n".join(meta_lines) + "\n")
    _atomic_write(exdir / "direct_media_urls.txt", "\n".join(dm_lines) + "\n")


def main():
    here = pathlib.Path(__file__).resolve().parent
    only = _arg("--only", "")
    prefix = _arg("--prefix", "webscans/webscan_rt")
    handle = _arg("--name", "janedoee")
    partial = "--partial-crawl" in sys.argv
    cfg_path = os.environ.get("ULTRA_RT_BURST_CFG") or ""
    cfg = json.loads(pathlib.Path(cfg_path).read_text(encoding="utf-8")) if cfg_path and os.path.exists(cfg_path) else {}

    n_hosts = int(cfg.get("n_hosts", 30))
    init_links = int(cfg.get("init_links", 150))
    burst_steps = int(cfg.get("burst_steps", 12))
    leaks_per_step = int(cfg.get("leaks_per_step", 25))
    step_interval = float(cfg.get("step_interval", 0.5))
    unchanged_pause = float(cfg.get("unchanged_pause", 1.8))
    n_cse_thumbs = int(cfg.get("n_cse_thumbs", 36))
    n_gallery = int(cfg.get("n_gallery", 12))
    hold_before_exit = float(cfg.get("hold_before_exit", 0.0))
    marker_file = cfg.get("marker_file", "")
    asset_cache = pathlib.Path(cfg.get("asset_cache", str(here)))
    hosts = [f"site{i:02d}.example" for i in range(1, n_hosts + 1)]
    crawl_path = here / f"{prefix}.crawl.json"

    if only == "scan":
        print(f"=== [scan] Presence scan for {handle} ===", flush=True)
        for i in range(min(12, n_hosts)):
            print(f"[scan] FOUND {hosts[i]}", flush=True)
        time.sleep(0.15)
        return

    if only == "cse":
        print(f"=== [cse] Google CSE for {handle} ===", flush=True)
        _write_cse(here, prefix, handle, hosts, n_cse_thumbs, asset_cache)
        print(f"[cse] wrote {n_cse_thumbs} thumbnails", flush=True)
        return

    if only == "gshots":
        print("=== [gshots] skipped in synthetic burst ===", flush=True)
        return

    if partial:
        weights = [1.0 / (i + 1.0) ** 2.0 for i in range(n_hosts)]
        wsum = sum(weights)
        counts = [max(4, int(round(init_links * w / wsum))) for w in weights]
        diff = init_links - sum(counts)
        counts[0] = max(4, counts[0] + diff)
        recs = _build_records(hosts, counts, handle)
        _atomic_write(crawl_path, json.dumps(recs))
        print(f"[crawl] partial seed {sum(counts)} links across {n_hosts} sites", flush=True)
        return

    # Phase 2: deterministic bursts of leaks_per_step every step_interval
    if crawl_path.exists():
        recs = json.loads(crawl_path.read_text(encoding="utf-8"))
        counts = [0] * n_hosts
        idx_map = {h: i for i, h in enumerate(hosts)}
        for r in recs:
            i = idx_map.get(r["domain"])
            if i is not None:
                counts[i] = len(r.get("pages", [])) + len(r.get("media", []))
    else:
        weights = [1.0 / (i + 1.0) ** 2.0 for i in range(n_hosts)]
        wsum = sum(weights)
        counts = [max(4, int(round(init_links * w / wsum))) for w in weights]
        counts[0] = max(4, counts[0] + init_links - sum(counts))
        recs = _build_records(hosts, counts, handle)
        _atomic_write(crawl_path, json.dumps(recs))

    def _log_marker(ev: dict):
        if not marker_file:
            return
        with open(marker_file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev) + "\n")

    print("=== [crawl] Deep crawl ===", flush=True)
    _log_marker({"event": "phase2_start", "ts": time.time(), "total": sum(counts)})

    half = max(1, burst_steps // 2)
    for step in range(1, burst_steps + 1):
        # Add leaks_per_step across sites (always leaving site01.example unchanged after step 2
        # so an expanded group's unchanged behavior is tested too)
        for k in range(leaks_per_step):
            hi = (step * 7 + k) % n_hosts
            if step > 2 and hi == 0:
                hi = 1
            counts[hi] += 1
        recs = _build_records(hosts, counts, handle)
        _atomic_write(crawl_path, json.dumps(recs))
        tot = sum(counts)
        _log_marker({"event": "burst", "step": step, "ts": time.time(), "total": tot})
        print(f"[crawl] [{min(n_hosts, step * 2)} / {n_hosts}] {hosts[step % n_hosts]} total={tot}", flush=True)
        for sub in range(3):
            print(f"[crawl]   + media batch {step}.{sub} ({tot} links)", flush=True)
        time.sleep(step_interval)
        if step == half and unchanged_pause > 0:
            _log_marker({"event": "unchanged_start", "ts": time.time(), "total": tot})
            print(f"[crawl] [{min(n_hosts, step * 2)} / {n_hosts}] checking mirrors...", flush=True)
            time.sleep(unchanged_pause)
            _log_marker({"event": "unchanged_end", "ts": time.time(), "total": tot})

    if hold_before_exit > 0:
        _log_marker({"event": "hold_ready", "ts": time.time(), "total": sum(counts)})
        time.sleep(hold_before_exit)

    print("=== [gallery] Building gallery ===", flush=True)
    print("=== [export] Exporting DMCA links ===", flush=True)
    _write_gallery_and_export(here, prefix, recs, n_gallery, asset_cache)
    _log_marker({"event": "phase2_done", "ts": time.time(), "total": sum(counts)})
    print(f"[export] done total={sum(counts)}", flush=True)


if __name__ == "__main__":
    main()
'''


# ---------------------------------------------------------------------------
# Client-side instrumentation (injected via context.add_init_script)
# ---------------------------------------------------------------------------
RT_CLIENT_INIT_JS = r"""
(() => {
  const nativeRAF = window.requestAnimationFrame.bind(window);
  const nativeCAF = window.cancelAnimationFrame.bind(window);
  const nativeSetTimeout = window.setTimeout.bind(window);
  const nativeClearTimeout = window.clearTimeout.bind(window);
  const nativeSetInterval = window.setInterval.bind(window);
  const nativeClearInterval = window.clearInterval.bind(window);

  const ROW_CONTAINERS = new Set([
    'bars', 'groups', 'toplist', 'gsites', 'gtop', 'feed', 'livewall', 'sesslist', 'megalist'
  ]);

  let simHidden = false;
  const hiddenRafQ = [];
  let hiddenRafNextId = 1;
  const hiddenRafCancelled = new Set();

  Object.defineProperty(Document.prototype, 'hidden', {
    configurable: true,
    get() { return simHidden; },
  });
  Object.defineProperty(Document.prototype, 'visibilityState', {
    configurable: true,
    get() { return simHidden ? 'hidden' : 'visible'; },
  });

  function freshEpoch(name) {
    return {
      name: name || 'init',
      t0: performance.now(),
      commitsThisFrame: 0,
      commitsPerFrame: [],
      renderFrames: 0,
      totalDomCommits: 0,
      mutationRecords: 0,
      nodesAdded: 0,
      nodesRemoved: 0,
      attrWrites: 0,
      textWrites: 0,
      rowsRebuilt: 0,
      rowsRebuiltByContainer: {},
      eventDurations: [],
      eventCountsByType: {},
      rafCallbackCount: 0,
      rafDurations: [],
      rafMsTotal: 0,
      setTimeoutFired: 0,
      setIntervalFired: 0,
      timersMsTotal: 0,
      longTasks: [],
      leaksTimeline: [],
      lastCount: -1,
    };
  }

  let cur = freshEpoch('init');
  let rafMonitorArmed = false;
  let lastRafTs = -1;

  function closeFrame() {
    rafMonitorArmed = false;
    if (cur.commitsThisFrame > 0) {
      cur.renderFrames++;
      cur.commitsPerFrame.push(cur.commitsThisFrame);
      cur.commitsThisFrame = 0;
    }
  }

  function noteMutationRecords(records) {
    if (!records || !records.length) return;
    cur.totalDomCommits++;
    cur.commitsThisFrame++;
    cur.mutationRecords += records.length;
    for (let i = 0; i < records.length; i++) {
      const r = records[i];
      if (r.type === 'childList') {
        const addN = r.addedNodes ? r.addedNodes.length : 0;
        const remN = r.removedNodes ? r.removedNodes.length : 0;
        cur.nodesAdded += addN;
        cur.nodesRemoved += remN;
        const tid = r.target && r.target.id;
        if (tid && ROW_CONTAINERS.has(tid) && (addN || remN)) {
          const n = addN + remN;
          cur.rowsRebuilt += n;
          cur.rowsRebuiltByContainer[tid] = (cur.rowsRebuiltByContainer[tid] || 0) + n;
        }
      } else if (r.type === 'attributes') {
        cur.attrWrites++;
      } else if (r.type === 'characterData') {
        cur.textWrites++;
      }
    }
    const hl = document.getElementById('h_leaks');
    if (hl) {
      const n = parseInt(String(hl.textContent || '').replace(/[^0-9]/g, ''), 10) || 0;
      if (n !== cur.lastCount) {
        cur.lastCount = n;
        cur.leaksTimeline.push({ n, wallMs: Date.now(), perfMs: Math.round(performance.now()) });
      }
    }
    if (!rafMonitorArmed && !simHidden) {
      rafMonitorArmed = true;
      nativeRAF(closeFrame);
    }
  }

  const mo = new MutationObserver(noteMutationRecords);
  const startObserve = () => {
    if (document.documentElement) {
      mo.observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true });
    } else {
      nativeSetTimeout(startObserve, 5);
    }
  };
  startObserve();

  try {
    new PerformanceObserver(list => {
      for (const e of list.getEntries()) {
        cur.longTasks.push({ dur: Math.round(e.duration), start: Math.round(e.startTime) });
      }
    }).observe({ type: 'longtask', buffered: true });
  } catch (e) {}

  window.setTimeout = function(fn, delay, ...args) {
    if (typeof fn !== 'function') return nativeSetTimeout(fn, delay, ...args);
    return nativeSetTimeout(function() {
      const t0 = performance.now();
      cur.setTimeoutFired++;
      try { return fn.apply(this, args); }
      finally { cur.timersMsTotal += (performance.now() - t0); }
    }, delay);
  };
  window.clearTimeout = nativeClearTimeout;

  window.setInterval = function(fn, delay, ...args) {
    if (typeof fn !== 'function') return nativeSetInterval(fn, delay, ...args);
    return nativeSetInterval(function() {
      const t0 = performance.now();
      cur.setIntervalFired++;
      try { return fn.apply(this, args); }
      finally { cur.timersMsTotal += (performance.now() - t0); }
    }, delay);
  };
  window.clearInterval = nativeClearInterval;

  window.requestAnimationFrame = function(cb) {
    if (typeof cb !== 'function') return nativeRAF(cb);
    const wrapped = (ts) => {
      if (ts !== lastRafTs) {
        noteMutationRecords(mo.takeRecords());
        closeFrame();
        lastRafTs = ts;
      }
      const t0 = performance.now();
      cur.rafCallbackCount++;
      try { return cb(ts); }
      finally {
        const dt = performance.now() - t0;
        cur.rafDurations.push(dt);
        cur.rafMsTotal += dt;
      }
    };
    if (simHidden) {
      const id = -hiddenRafNextId++;
      hiddenRafQ.push({ id, cb: wrapped });
      return id;
    }
    return nativeRAF(wrapped);
  };
  window.cancelAnimationFrame = function(id) {
    if (id < 0) { hiddenRafCancelled.add(id); return; }
    return nativeCAF(id);
  };

  const OrigES = window.EventSource;
  if (OrigES) {
    const origAdd = OrigES.prototype.addEventListener;
    OrigES.prototype.addEventListener = function(type, listener, opts) {
      if (typeof listener !== 'function') return origAdd.call(this, type, listener, opts);
      const wrapped = function(ev) {
        const t0 = performance.now();
        try { return listener.call(this, ev); }
        finally {
          const dt = performance.now() - t0;
          cur.eventDurations.push(dt);
          cur.eventCountsByType[type] = (cur.eventCountsByType[type] || 0) + 1;
        }
      };
      return origAdd.call(this, type, wrapped, opts);
    };
  }

  function summarize(ep) {
    if (ep.commitsThisFrame > 0) {
      ep.renderFrames++;
      ep.commitsPerFrame.push(ep.commitsThisFrame);
      ep.commitsThisFrame = 0;
    }
    const cpf = ep.commitsPerFrame.slice().sort((a, b) => a - b);
    const durs = ep.eventDurations.slice().sort((a, b) => a - b);
    const rafDurs = ep.rafDurations.slice().sort((a, b) => a - b);
    const med = arr => arr.length ? arr[Math.floor(arr.length / 2)] : 0;
    const evTotal = durs.reduce((a, b) => a + b, 0);
    const ltDurs = ep.longTasks.map(x => x.dur);
    const tbt = ltDurs.reduce((a, d) => a + Math.max(0, d - 50), 0);
    return {
      name: ep.name,
      duration_ms: Math.round(performance.now() - ep.t0),
      render_frames: ep.renderFrames,
      total_dom_commits: ep.totalDomCommits,
      commits_per_frame_median: med(cpf),
      commits_per_frame_max: cpf.length ? cpf[cpf.length - 1] : 0,
      dom_mutations: ep.mutationRecords,
      dom_nodes_touched: ep.nodesAdded + ep.nodesRemoved + ep.attrWrites + ep.textWrites,
      nodes_added: ep.nodesAdded,
      nodes_removed: ep.nodesRemoved,
      attr_writes: ep.attrWrites,
      text_writes: ep.textWrites,
      rows_rebuilt: ep.rowsRebuilt,
      rows_rebuilt_by_container: ep.rowsRebuiltByContainer,
      event_count: durs.length,
      event_counts_by_type: ep.eventCountsByType,
      event_ms_median: Number(med(durs).toFixed(3)),
      event_ms_max: Number((durs.length ? durs[durs.length - 1] : 0).toFixed(3)),
      event_ms_total: Number(evTotal.toFixed(2)),
      raf_ms_median: Number(med(rafDurs).toFixed(3)),
      raf_ms_max: Number((rafDurs.length ? rafDurs[rafDurs.length - 1] : 0).toFixed(3)),
      raf_ms_total: Number(ep.rafMsTotal.toFixed(2)),
      timer_cb_ms_total: Number(ep.timersMsTotal.toFixed(2)),
      js_work_ms_total: Number((evTotal + ep.rafMsTotal + ep.timersMsTotal).toFixed(2)),
      timers_fired: ep.setTimeoutFired + ep.setIntervalFired + ep.rafCallbackCount,
      settimeout_fired: ep.setTimeoutFired,
      setinterval_fired: ep.setIntervalFired,
      raf_fired: ep.rafCallbackCount,
      timers_ms_total: Number((ep.timersMsTotal + ep.rafMsTotal).toFixed(2)),
      long_tasks: ltDurs.length,
      longest_block_ms: ltDurs.length ? Math.max(...ltDurs) : 0,
      tbt_ms: tbt,
      leaks_timeline: ep.leaksTimeline,
    };
  }

  window.__RT = {
    reset(name) {
      mo.takeRecords();
      cur = freshEpoch(name);
      return true;
    },
    snapshot() {
      noteMutationRecords(mo.takeRecords());
      return summarize(cur);
    },
    setHidden(flag) {
      const next = !!flag;
      if (next === simHidden) return simHidden;
      simHidden = next;
      document.dispatchEvent(new Event('visibilitychange'));
      if (!simHidden && hiddenRafQ.length) {
        const q = hiddenRafQ.splice(0, hiddenRafQ.length);
        nativeRAF(ts => {
          for (const item of q) {
            if (!hiddenRafCancelled.has(item.id)) {
              try { item.cb(ts); } catch (e) {}
            }
          }
          hiddenRafCancelled.clear();
        });
      }
      return simHidden;
    },
  };
})();
"""


def _launch_browser(pw):
    launch_args = ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"]
    try:
        return pw.chromium.launch(headless=True, args=launch_args)
    except Exception:
        return pw.chromium.launch(headless=True, channel="chrome", args=launch_args)


def _start_trace(cdp) -> list:
    traces = []
    cdp.on("Tracing.dataCollected", lambda e: traces.extend(e.get("value", [])))
    cdp.send(
        "Tracing.start",
        {
            "traceConfig": {
                "includedCategories": [
                    "devtools.timeline",
                    "disabled-by-default-devtools.timeline",
                    "disabled-by-default-devtools.timeline.stack",
                ]
            },
            "transferMode": "ReportEvents",
        },
    )
    return traces


_TRACE_SCRIPT = frozenset({
    "EvaluateScript", "FunctionCall", "EventDispatch", "FireAnimationFrame",
    "TimerFire", "FireIdleCallback", "RunMicrotasks", "XHRReadyStateChange",
    "XHRLoad", "V8.Execute", "v8.callFunction", "v8.compile", "v8.run",
    "CompileScript", "ParseScript", "GCEvent", "MajorGC", "MinorGC",
})
_TRACE_LAYOUT_STYLE = frozenset({
    "UpdateLayoutTree", "RecalculateStyles", "Layout", "ParseHTML",
    "ParseAuthorStyleSheet", "ScheduleStyleRecalculation", "InvalidateLayout",
})
_TRACE_PAINT = frozenset({
    "PrePaint", "Paint", "PaintImage", "Decode Image", "UpdateLayerTree",
    "Commit", "CompositeLayers", "Layerize", "HitTest",
})
_TRACE_TASK = frozenset({"RunTask", "ThreadControllerImpl::RunTask", "BeginMainThreadFrame"})
_TRACE_CAT_PRIO = {"other": 0, "script": 1, "layout_style": 2, "paint": 3}


def _trace_event_cat(name: str) -> str | None:
    if name in _TRACE_PAINT:
        return "paint"
    if name in _TRACE_LAYOUT_STYLE:
        return "layout_style"
    if name in _TRACE_SCRIPT:
        return "script"
    if name in _TRACE_TASK:
        return "other"
    return None


def _merge_intervals_ms(spans: list[tuple[float, float]]) -> float:
    if not spans:
        return 0.0
    ordered = sorted(spans)
    cur_s, cur_e = ordered[0]
    tot = 0.0
    for s, e in ordered[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            tot += cur_e - cur_s
            cur_s, cur_e = s, e
    tot += cur_e - cur_s
    return round(tot / 1000.0, 2)


def _summarize_main_thread_trace(traces: list) -> dict:
    """Extract forced layouts and non-overlapping whole main-thread timing from CDP trace events."""
    forced = 0
    total_layouts = 0
    samples = []
    renderer_mains: set[tuple] = set()
    thread_score: dict[tuple, float] = {}

    for ev in traces:
        ph = ev.get("ph")
        name = ev.get("name") or ""
        if ph == "M" and name == "thread_name":
            tname = (ev.get("args") or {}).get("name")
            if tname == "CrRendererMain":
                renderer_mains.add((ev.get("pid"), ev.get("tid")))
            continue
        if name == "Layout":
            total_layouts += 1
            st = ((ev.get("args") or {}).get("beginData") or {}).get("stackTrace")
            if st:
                forced += 1
                if len(samples) < 8:
                    top = st[0] if isinstance(st, list) and st else {}
                    samples.append(f"{top.get('functionName') or '<anon>'}:{top.get('lineNumber')}:{top.get('columnNumber')}")
        if _trace_event_cat(name) is not None and ph in ("X", "B"):
            key = (ev.get("pid"), ev.get("tid"))
            thread_score[key] = thread_score.get(key, 0.0) + max(1.0, float(ev.get("dur") or 0.0))

    candidates = [k for k in renderer_mains if k in thread_score] or list(thread_score)
    main_key = max(candidates, key=lambda k: thread_score[k]) if candidates else None

    spans: list[tuple[float, float, str]] = []
    raf_spans: list[tuple[float, float]] = []
    if main_key is not None:
        # Pair B/E events in timestamp order per thread and collect X complete events.
        open_stack: list[tuple[str, float]] = []
        main_evs = [ev for ev in traces if (ev.get("pid"), ev.get("tid")) == main_key and ev.get("ph") in ("X", "B", "E")]
        main_evs.sort(key=lambda e: float(e.get("ts") or 0.0))
        for ev in main_evs:
            ph = ev.get("ph")
            name = ev.get("name") or ""
            ts = float(ev.get("ts") or 0.0)
            if ph == "X":
                dur = float(ev.get("dur") or 0.0)
                if dur <= 0:
                    continue
                cat = _trace_event_cat(name)
                if cat is not None:
                    spans.append((ts, ts + dur, cat))
                if name == "FireAnimationFrame":
                    raf_spans.append((ts, ts + dur))
            elif ph == "B":
                open_stack.append((name, ts))
            elif ph == "E" and open_stack:
                for i in range(len(open_stack) - 1, -1, -1):
                    b_name, b_ts = open_stack[i]
                    if not name or b_name == name:
                        open_stack.pop(i)
                        if ts > b_ts:
                            cat = _trace_event_cat(b_name)
                            if cat is not None:
                                spans.append((b_ts, ts, cat))
                            if b_name == "FireAnimationFrame":
                                raf_spans.append((b_ts, ts))
                        break

    # Sweep-line exclusive attribution: innermost (shortest) active span owns each slice (zero double-counting).
    sl = []
    for idx, (s, e, cat) in enumerate(spans):
        if e > s:
            dur = e - s
            prio = _TRACE_CAT_PRIO[cat]
            sl.append((s, 1, idx, dur, prio, cat))
            sl.append((e, 0, idx, dur, prio, cat))
    sl.sort(key=lambda x: (x[0], x[1]))
    active: dict[int, tuple[float, int, str]] = {}
    totals_us = {"script": 0.0, "layout_style": 0.0, "paint": 0.0, "other": 0.0}
    prev_ts = None
    i = 0
    n = len(sl)
    while i < n:
        ts = sl[i][0]
        if prev_ts is not None and ts > prev_ts and active:
            _, _, win_cat = min(active.values())
            totals_us[win_cat] += ts - prev_ts
        while i < n and sl[i][0] == ts:
            _, kind, idx, dur, prio, cat = sl[i]
            if kind == 1:
                active[idx] = (dur, -prio, cat)
            else:
                active.pop(idx, None)
            i += 1
        prev_ts = ts

    script_ms = round(totals_us["script"] / 1000.0, 2)
    layout_style_ms = round(totals_us["layout_style"] / 1000.0, 2)
    paint_ms = round(totals_us["paint"] / 1000.0, 2)
    other_ms = round(totals_us["other"] / 1000.0, 2)
    main_thread_ms_total = round(sum(totals_us.values()) / 1000.0, 2)
    return {
        "forced_layouts": forced,
        "total_layouts": total_layouts,
        "forced_layout_samples": samples,
        "main_thread_ms_total": main_thread_ms_total,
        "trace_script_ms": script_ms,
        "trace_layout_style_ms": layout_style_ms,
        "trace_paint_ms": paint_ms,
        "trace_other_ms": other_ms,
        "trace_raf_ms": _merge_intervals_ms(raf_spans),
    }


def _stop_trace(cdp, page, traces: list) -> dict:
    done = []
    cdp.on("Tracing.tracingComplete", lambda e: done.append(1))
    try:
        cdp.send("Tracing.end")
        for _ in range(100):
            if done:
                break
            page.wait_for_timeout(20)
    except Exception:
        pass
    return _summarize_main_thread_trace(traces)


def _attach_page_guards(ctx, page, non_loopback: list, throttle: bool):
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
    return cdp


def _extract_page_state(page, expand_dom: str = "site01.example") -> dict:
    """Capture visible counts, domains, open-group links, images, and status badge for parity diffing."""
    if page.locator("#cardpop.show").count() > 0:
        page.click("#cardclose")
        page.wait_for_timeout(120)
    if expand_dom:
        det = page.locator(f'#groups details[data-dom="{expand_dom}"]')
        if det.count() > 0:
            is_open = det.first.evaluate("el => el.open")
            if not is_open:
                det.first.locator("summary").evaluate("el => el.click()")
            page.wait_for_function(
                f"""() => {{
                    const d = document.querySelector('#groups details[data-dom="{expand_dom}"]');
                    return d && d.open && d.querySelectorAll('ul a').length > 0 && !d.querySelector('li[data-status]');
                }}""",
                timeout=15000,
            )
    return page.evaluate(
        """(dom) => {
            const pnum = id => parseInt(String((document.getElementById(id) || {}).textContent || '').replace(/[^0-9]/g, ''), 10) || 0;
            const det = dom ? document.querySelector(`#groups details[data-dom="${dom}"]`) : null;
            const links = det ? [...det.querySelectorAll('ul a')].map(a => a.href).sort() : [];
            const doms = [...document.querySelectorAll('#groups details.lg')].map(d => [
                d.getAttribute('data-dom'),
                parseInt(String((d.querySelector('[data-n]') || {}).textContent || '').replace(/[^0-9]/g, ''), 10) || 0,
            ]).sort((a, b) => a[0].localeCompare(b[0]));
            const shots = [...document.querySelectorAll('#shotgrid .shot img')].map(i => i.getAttribute('src')).sort();
            const galleryShots = shots.filter(s => s && s.startsWith('/asset'));
            const wall = document.querySelectorAll('#livewall .wtile img').length;
            const hero = document.querySelectorAll('#herofaces img').length;
            const badge = (document.getElementById('statusbadge') || {}).textContent || '';
            const phase = document.body.classList.contains('phase-done') ? 'done'
                : (document.body.classList.contains('phase-scanning') ? 'scanning' : 'idle');
            return {
                phase,
                badge,
                reconnecting: badge.includes('reconnecting'),
                h_leaks: pnum('h_leaks'),
                h_sites: pnum('h_sites'),
                s_total: pnum('s_total'),
                s_likely: pnum('s_likely'),
                s_dm: pnum('s_dm'),
                domain_count: doms.length,
                domains: doms,
                open_group_links_count: links.length,
                open_group_links: links,
                shots_count: shots.length,
                gallery_shots_count: galleryShots.length,
                gallery_shots: galleryShots,
                shots,
                wall_tiles: wall,
                hero_faces: hero,
            };
        }""",
        expand_dom,
    )


def _compare_page_states(actual: dict, fresh: dict, label: str) -> list[str]:
    diffs = []
    for k in ("phase", "h_leaks", "h_sites", "s_total", "s_likely", "s_dm", "domain_count", "gallery_shots_count"):
        if actual.get(k) != fresh.get(k):
            diffs.append(f"{label}.{k}: actual={actual.get(k)} != fresh={fresh.get(k)}")
    if actual.get("reconnecting"):
        diffs.append(f"{label}: stuck reconnecting badge ({actual.get('badge')!r})")
    if actual.get("domains") != fresh.get("domains"):
        diffs.append(f"{label}.domains mismatch ({len(actual.get('domains', []))} vs {len(fresh.get('domains', []))})")
    if actual.get("open_group_links") != fresh.get("open_group_links"):
        a_s, f_s = set(actual.get("open_group_links") or []), set(fresh.get("open_group_links") or [])
        diffs.append(f"{label}.open_group_links: actual={len(a_s)} fresh={len(f_s)} missing={len(f_s - a_s)} extra={len(a_s - f_s)}")
    if fresh.get("wall_tiles", 0) > 0 and actual.get("wall_tiles", 0) == 0:
        diffs.append(f"{label}.wall_tiles: actual=0 while fresh={fresh.get('wall_tiles')}")
    if fresh.get("hero_faces", 0) > 0 and actual.get("hero_faces", 0) != fresh.get("hero_faces", 0):
        diffs.append(f"{label}.hero_faces: actual={actual.get('hero_faces')} != fresh={fresh.get('hero_faces')}")
    if actual.get("gallery_shots") != fresh.get("gallery_shots"):
        diffs.append(f"{label}.gallery_shots mismatch ({len(actual.get('gallery_shots', []))} vs {len(fresh.get('gallery_shots', []))})")
    return diffs


def _start_rt_server(
    ultra_dir: pathlib.Path,
    shim_dir: pathlib.Path,
    stub_port: int,
    scan_enabled: bool = True,
    burst_cfg: pathlib.Path | None = None,
    extra_args: list[str] | None = None,
):
    stats_path = ultra_dir / ".rt_stats.json"
    pids_file = ultra_dir / ".rt_pids.txt"
    extra_env = {
        "ULTRA_BENCH_STUB_PORT": str(stub_port),
        "ULTRA_RT_STATS_PATH": str(stats_path),
        "ULTRA_PIDS_FILE": str(pids_file),
    }
    if burst_cfg is not None:
        extra_env["ULTRA_RT_BURST_CFG"] = str(burst_cfg)
    bin_dir = shim_dir.parent / "bin"
    if not extra_args:
        proc, err_fh, err_path, base = _start_ultra_server_common(
            ultra_dir,
            scan_enabled=scan_enabled,
            shim_dir=shim_dir,
            bin_dir=bin_dir,
            extra_env=extra_env,
            capture_err=True,
            start_new_session=True,
        )
    else:
        port = free_port()
        tmp_dir = ultra_dir / ".bench_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(ultra_dir),
            "TMPDIR": str(tmp_dir),
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "SCAN_ENABLED": "1" if scan_enabled else "0",
            "INCOGNITON_DISABLE": "1",
            "PYTHONPATH": str(shim_dir),
        }
        env.update(extra_env)
        err_path = ultra_dir / "server.err"
        err_fh = open(err_path, "w")
        proc = subprocess.Popen(
            [sys.executable, "live_stream_site.py", "--no-open", "--port", str(port)] + extra_args,
            cwd=str(ultra_dir),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            close_fds=True,
            start_new_session=True,
        )
        base = f"http://127.0.0.1:{port}"
        for _ in range(150):
            try:
                with urllib.request.urlopen(base + "/healthz", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(0.05)
        else:
            stop_proc(proc, err_fh, pids_file=pids_file)
            raise RuntimeError("ultra server with extra_args did not start")

    sp = urllib.parse.urlsplit(base)
    proxy = CuttableWireProxy("127.0.0.1", sp.port)
    proxy.start()
    return proc, err_fh, pids_file, stats_path, proxy, base


def _prep_burst_dir(ultra_src: pathlib.Path, asset_cache: pathlib.Path, burst_cfg_dict: dict):
    tmp = tempfile.TemporaryDirectory(prefix="ultra-nrt-")
    ultra_dir = pathlib.Path(tmp.name) / "ultra"
    copy_ultra_tree(ultra_src, ultra_dir)
    write_stub_detection_map(ultra_dir, n_hosts=int(burst_cfg_dict.get("n_hosts", 30)))
    (ultra_dir / "pipeline_steps.py").write_text(SYNTH_PIPELINE_SRC, encoding="utf-8")
    marker_path = pathlib.Path(tmp.name) / "markers.jsonl"
    cfg = dict(burst_cfg_dict)
    cfg["asset_cache"] = str(asset_cache)
    cfg["marker_file"] = str(marker_path)
    cfg_path = pathlib.Path(tmp.name) / "burst_cfg.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return tmp, ultra_dir, cfg_path, marker_path


def _read_markers(marker_path: pathlib.Path) -> list[dict]:
    if not marker_path.exists():
        return []
    out = []
    for ln in marker_path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            try:
                out.append(json.loads(ln))
            except Exception:
                pass
    return out


def _compute_leak_latencies(markers: list[dict], timeline: list[dict]) -> dict:
    """Compute time from crawl.json burst write -> browser #h_leaks reaching that total."""
    bursts = [m for m in markers if m.get("event") == "burst"]
    lats = []
    for b in bursts:
        w_ms = b["ts"] * 1000.0
        target = int(b["total"])
        hit = next((t["wallMs"] for t in timeline if t["n"] >= target and t["wallMs"] >= w_ms - 50), None)
        if hit is not None:
            lats.append(max(0.0, hit - w_ms))
    if not lats:
        return {"leak_visible_p50_ms": None, "leak_visible_max_ms": None, "samples": 0}
    return {
        "leak_visible_p50_ms": round(statistics.median(lats), 1),
        "leak_visible_max_ms": round(max(lats), 1),
        "samples": len(lats),
    }


def _poll_count_from_summary(summary: dict) -> tuple[int, dict]:
    poll_routes = ("/api/state", "/api/sessions", "/api/assets", "/api/domain-links")
    by_r = {}
    tot = 0
    for r in poll_routes:
        n = int((summary["by_route"].get(r) or {}).get("reqs", 0))
        if n:
            by_r[r] = n
            tot += n
    return tot, by_r


# ---------------------------------------------------------------------------
# Scenario 1 & 2: burst_50ps & whale_stream
# ---------------------------------------------------------------------------
def measure_stream_scenario(
    browser,
    ultra_src: pathlib.Path,
    shim_dir: pathlib.Path,
    asset_cache: pathlib.Path,
    stub_port: int,
    vp_name: str,
    vp_size: dict,
    throttle: bool,
    cfg: dict,
    shot_dir: pathlib.Path | None = None,
    name: str = "burst_50ps",
) -> dict:
    tmp, ultra_dir, cfg_path, marker_path = _prep_burst_dir(ultra_src, asset_cache, cfg)
    proc = err_fh = pids_file = proxy = ctx = None
    non_loopback = []
    try:
        proc, err_fh, pids_file, stats_path, proxy, raw_base = _start_rt_server(
            ultra_dir, shim_dir, stub_port, scan_enabled=True, burst_cfg=cfg_path
        )
        ctx = browser.new_context(viewport=vp_size)
        ctx.add_init_script(RT_CLIENT_INIT_JS)
        page = ctx.new_page()
        cdp = _attach_page_guards(ctx, page, non_loopback, throttle)

        # Start scan via API so we enter /s/<slug> directly on the streaming scan
        req = urllib.request.Request(
            f"{raw_base}/api/scan",
            data=json.dumps({"handle": "janedoee", "aliases": ["jdoeex"], "no_variations": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        slug = json.loads(urllib.request.urlopen(req, timeout=10).read())["slug"]
        page.goto(f"{proxy.base_url}/s/{slug}", wait_until="domcontentloaded", timeout=30000)

        # Wait until initial seed crawl has rendered on screen, expand site01.example
        page.wait_for_function(
            "() => document.querySelectorAll('#groups details.lg').length >= 10",
            timeout=30000,
        )
        det = page.locator('#groups details[data-dom="site01.example"] summary')
        if det.count() > 0:
            det.first.click()
            page.wait_for_timeout(300)

        if shot_dir is not None:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"{name}-{vp_name}-mid.png"))

        # Begin burst measurement window (set_epoch preserves already-open SSE connections)
        proxy.set_epoch("burst")
        cpu0 = _proc_cpu_ms(proc.pid)
        st0 = _read_rt_stats(proc.pid, stats_path)
        t0 = time.monotonic()
        traces = _start_trace(cdp)
        page.evaluate("window.__RT.reset('burst')")

        # Wait until unchanged pause window to separately measure unchanged-tick DOM rebuilds
        unchanged_res = None
        deadline = time.monotonic() + 60.0
        saw_unchanged = False
        while time.monotonic() < deadline:
            ms = _read_markers(marker_path)
            if not saw_unchanged and any(m.get("event") == "unchanged_start" for m in ms):
                saw_unchanged = True
                # Snapshot burst so far, take a sub-window during unchanged ticks
                # (we read rows_rebuilt delta via separate page evaluate without resetting burst!)
                u0 = page.evaluate("window.__RT.snapshot()")
                while time.monotonic() < deadline:
                    if any(m.get("event") == "unchanged_end" for m in _read_markers(marker_path)):
                        break
                    page.wait_for_timeout(100)
                u1 = page.evaluate("window.__RT.snapshot()")
                unchanged_res = {
                    "rows_rebuilt": u1["rows_rebuilt"] - u0["rows_rebuilt"],
                    "dom_mutations": u1["dom_mutations"] - u0["dom_mutations"],
                    "dom_nodes_touched": u1["dom_nodes_touched"] - u0["dom_nodes_touched"],
                    "rows_by_container": {
                        k: u1["rows_rebuilt_by_container"].get(k, 0) - u0["rows_rebuilt_by_container"].get(k, 0)
                        for k in set(u1["rows_rebuilt_by_container"]) | set(u0["rows_rebuilt_by_container"])
                        if u1["rows_rebuilt_by_container"].get(k, 0) - u0["rows_rebuilt_by_container"].get(k, 0) > 0
                    },
                }
            if any(m.get("event") == "phase2_done" for m in ms):
                # Wait for browser to reflect final phase=done
                try:
                    page.wait_for_function("() => document.body.classList.contains('phase-done')", timeout=10000)
                except Exception:
                    pass
                break
            page.wait_for_timeout(120)

        page.wait_for_timeout(400)
        rt_snap = page.evaluate("window.__RT.snapshot()")
        trace_res = _stop_trace(cdp, page, traces)
        elapsed_s = max(0.1, time.monotonic() - t0)
        cpu_ms = round(_proc_cpu_ms(proc.pid) - cpu0, 2)
        st_diff = _diff_stats(st0, _read_rt_stats(proc.pid, stats_path))
        net_sum = _summarize_records(proxy.snapshot_records(), epoch="burst")
        polls, polls_by_route = _poll_count_from_summary(net_sum)
        markers = _read_markers(marker_path)
        lat = _compute_leak_latencies(markers, rt_snap["leaks_timeline"])

        if shot_dir is not None:
            if page.locator("#cardpop.show").count() > 0:
                page.click("#cardclose")
                page.wait_for_timeout(150)
            page.screenshot(path=str(shot_dir / f"{name}-{vp_name}-done.png"))

        ticks = max(1, st_diff.get("build_report_live_calls", 0))
        crawl_reads = st_diff.get("crawl_file_opens", 0)
        ev_n = max(1, rt_snap["event_count"])
        main_thread_ms_total = (
            trace_res["main_thread_ms_total"]
            if trace_res["main_thread_ms_total"] > 0
            else rt_snap["js_work_ms_total"]
        )

        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")

        return {
            "viewport": vp_name,
            "elapsed_s": round(elapsed_s, 2),
            "render_frames": rt_snap["render_frames"],
            "total_dom_commits": rt_snap["total_dom_commits"],
            "commits_per_frame_median": rt_snap["commits_per_frame_median"],
            "commits_per_frame_max": rt_snap["commits_per_frame_max"],
            "event_count": rt_snap["event_count"],
            "ms_per_event": round(main_thread_ms_total / ev_n, 2),
            "main_thread_ms_total": main_thread_ms_total,
            "script_ms_per_event": round(trace_res["trace_script_ms"] / ev_n, 2),
            "layout_style_ms_per_event": round(trace_res["trace_layout_style_ms"] / ev_n, 2),
            "paint_ms_per_event": round(trace_res["trace_paint_ms"] / ev_n, 2),
            "other_ms_per_event": round(trace_res["trace_other_ms"] / ev_n, 2),
            "js_work_ms_per_event": round(rt_snap["js_work_ms_total"] / ev_n, 2),
            "raf_ms_total": rt_snap["raf_ms_total"],
            "trace_raf_ms": trace_res["trace_raf_ms"],
            "listener_ms_per_event_median": rt_snap["event_ms_median"],
            "listener_ms_per_event_max": rt_snap["event_ms_max"],
            "dom_nodes_touched": rt_snap["dom_nodes_touched"],
            "dom_nodes_per_event": round(rt_snap["dom_nodes_touched"] / ev_n, 1),
            "rows_rebuilt": rt_snap["rows_rebuilt"],
            "rows_rebuilt_by_container": rt_snap["rows_rebuilt_by_container"],
            "unchanged_window": unchanged_res,
            "forced_layouts": trace_res["forced_layouts"],
            "forced_layout_samples": trace_res["forced_layout_samples"],
            "long_tasks": rt_snap["long_tasks"],
            "longest_block_ms": rt_snap["longest_block_ms"],
            "tbt_ms": rt_snap["tbt_ms"],
            "timers_fired": rt_snap["timers_fired"],
            "timers_per_min": round(rt_snap["timers_fired"] * 60.0 / elapsed_s, 1),
            "polls": polls,
            "polls_by_route": polls_by_route,
            "sse_wire_bytes": net_sum["total_wire_bytes"],
            "leak_visible_p50_ms": lat["leak_visible_p50_ms"],
            "leak_visible_max_ms": lat["leak_visible_max_ms"],
            "server_cpu_ms": cpu_ms,
            "server_cpu_pct": round(cpu_ms / (elapsed_s * 10.0), 1),
            "producer_ticks": st_diff.get("build_report_live_calls", 0),
            "crawl_file_opens": crawl_reads,
            "crawl_reads_per_tick": round(crawl_reads / ticks, 3),
            "mega_file_opens": st_diff.get("mega_file_opens", 0),
            "stream_new_media_calls": st_diff.get("stream_new_media_calls", 0),
            "hub_snapshot_calls": st_diff.get("hub_snapshot_calls", 0),
        }
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if proxy is not None:
            proxy.stop()
        if proc is not None:
            stop_proc(proc, err_fh, pids_file=pids_file)
        tmp.cleanup()


# ---------------------------------------------------------------------------
# Scenario 3: sse_reconnect (drop + resume mid-burst)
# ---------------------------------------------------------------------------
def measure_sse_reconnect(
    browser,
    ultra_src: pathlib.Path,
    shim_dir: pathlib.Path,
    asset_cache: pathlib.Path,
    stub_port: int,
) -> dict:
    cfg = {
        "n_hosts": 30,
        "init_links": 200,
        "burst_steps": 14,
        "leaks_per_step": 25,
        "step_interval": 0.5,
        "unchanged_pause": 0.0,
        "n_cse_thumbs": 36,
        "n_gallery": 12,
    }
    tmp, ultra_dir, cfg_path, marker_path = _prep_burst_dir(ultra_src, asset_cache, cfg)
    proc = err_fh = pids_file = proxy = ctx = None
    non_loopback = []
    try:
        proc, err_fh, pids_file, stats_path, proxy, raw_base = _start_rt_server(
            ultra_dir, shim_dir, stub_port, scan_enabled=True, burst_cfg=cfg_path
        )
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx.add_init_script(RT_CLIENT_INIT_JS)
        page = ctx.new_page()
        _attach_page_guards(ctx, page, non_loopback, False)

        req = urllib.request.Request(
            f"{raw_base}/api/scan",
            data=json.dumps({"handle": "janedoee", "aliases": ["jdoeex"], "no_variations": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        slug = json.loads(urllib.request.urlopen(req, timeout=10).read())["slug"]
        page.goto(f"{proxy.base_url}/s/{slug}", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_function("() => document.querySelectorAll('#groups details.lg').length >= 10", timeout=30000)

        # Wait for burst step 3, then drop BOTH SSE streams mid-burst
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if any(m.get("event") == "burst" and m.get("step", 0) >= 3 for m in _read_markers(marker_path)):
                break
            page.wait_for_timeout(100)

        proxy.set_epoch("reconnect")
        dropped = proxy.drop_sse("/api/")
        # Wait for scan completion and client recovery
        page.wait_for_function(
            "() => document.body.classList.contains('phase-done') && !(document.getElementById('statusbadge')?.textContent || '').includes('reconnecting')",
            timeout=45000,
        )
        page.wait_for_timeout(800)

        # Inspect reconnect epoch traffic
        recs = proxy.snapshot_records(epoch="reconnect")
        stream_recs = [r for r in recs if r["route"] == "/api/stream"]
        scan_recs = [r for r in recs if r["route"] == "/api/scan/stream"]
        net_sum = _summarize_records(proxy.snapshot_records(), epoch="reconnect")
        sse_evs = net_sum["sse_events"]
        snaps_resent = (sse_evs.get("/api/stream [snapshot]") or {}).get("count", 0)
        assets_resent = (sse_evs.get("/api/stream [assets]") or {}).get("count", 0)
        scan_snaps_resent = (sse_evs.get("/api/scan/stream [snapshot]") or {}).get("count", 0)
        sent_last_id = any(bool(r.get("last_event_id")) for r in stream_recs)

        # Check duplicate console log lines
        log_lines = page.evaluate(
            "() => (document.getElementById('scanlog')?.textContent || '').split('\\n').filter(Boolean)"
        )
        dup_log_lines = len(log_lines) - len(set(log_lines))

        # Wait for gallery reveal to finish on the reconnected tab as well
        page.wait_for_function(
            f"() => document.querySelectorAll('#shotgrid .shot img[src^=\"/asset\"]').length >= {cfg['n_gallery']}",
            timeout=20000,
        )
        page.wait_for_timeout(400)
        actual_state = _extract_page_state(page, "site01.example")

        # Fresh page load for exact parity comparison
        fresh_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        try:
            fp = fresh_ctx.new_page()
            fp.goto(f"{proxy.base_url}/s/{slug}", wait_until="domcontentloaded", timeout=30000)
            fp.wait_for_function(
                f"() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot img[src^=\"/asset\"]').length >= {cfg['n_gallery']}",
                timeout=30000,
            )
            fp.wait_for_timeout(400)
            fresh_state = _extract_page_state(fp, "site01.example")
        finally:
            fresh_ctx.close()

        diffs = _compare_page_states(actual_state, fresh_state, "sse_reconnect")
        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")

        return {
            "dropped_sockets": dropped,
            "reconnect_stream_reqs": len(stream_recs),
            "reconnect_scan_stream_reqs": len(scan_recs),
            "sent_last_event_id": sent_last_id,
            "reconnect_wire_bytes": net_sum["total_wire_bytes"],
            "stream_wire_bytes": (net_sum["by_route"].get("/api/stream") or {}).get("wire_bytes", 0),
            "snapshots_resent": snaps_resent,
            "assets_resent": assets_resent,
            "scan_snapshots_resent": scan_snaps_resent,
            "duplicate_log_lines": dup_log_lines,
            "badge_stuck": actual_state["reconnecting"],
            "matches_fresh_load": len(diffs) == 0,
            "diffs": diffs,
        }
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if proxy is not None:
            proxy.stop()
        if proc is not None:
            stop_proc(proc, err_fh, pids_file=pids_file)
        tmp.cleanup()


# ---------------------------------------------------------------------------
# Scenario 4: viewers_20 (1 browser + 19 concurrent gzipped SSE clients)
# ---------------------------------------------------------------------------
def _sse_viewer_worker(host: str, port: int, path: str, stop_ev: threading.Event, out: dict):
    """Lightweight real HTTP/1.1 gzipped SSE viewer reading until scan done or stop_ev."""
    s = None
    wire_bytes = 0
    events = 0
    last_total = 0
    last_phase = ""
    try:
        s = socket.create_connection((host, port), timeout=10)
        s.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nAccept-Encoding: gzip\r\nConnection: keep-alive\r\n\r\n".encode("ascii")
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            c = s.recv(65536)
            if not c:
                break
            buf += c
        if b"\r\n\r\n" not in buf:
            return
        hdr, body = buf.split(b"\r\n\r\n", 1)
        is_gz = b"content-encoding: gzip" in hdr.lower()
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if is_gz else None
        sse_buf = b""

        def _consume(chunk: bytes):
            nonlocal wire_bytes, events, last_total, last_phase, sse_buf
            if not chunk:
                return
            wire_bytes += len(chunk)
            dec = decomp.decompress(chunk) if decomp is not None else chunk
            sse_buf += dec
            while b"\n\n" in sse_buf:
                idx = sse_buf.index(b"\n\n")
                fr = sse_buf[:idx]
                sse_buf = sse_buf[idx + 2:]
                ev_type = ""
                data = ""
                for ln in fr.decode("utf-8", "replace").splitlines():
                    if ln.startswith("event:"):
                        ev_type = ln[6:].strip()
                    elif ln.startswith("data:"):
                        data += ln[5:].strip()
                if ev_type in ("snapshot", "batch") and data:
                    events += 1
                    try:
                        obj = json.loads(data)
                        st = obj.get("state", obj)
                        rep = st.get("report") or {}
                        last_total = int(rep.get("total") or last_total)
                        last_phase = rep.get("phase") or last_phase
                    except Exception:
                        pass

        _consume(body)
        s.settimeout(0.25)
        while not stop_ev.is_set():
            try:
                c = s.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not c:
                break
            _consume(c)
    except Exception:
        pass
    finally:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
        out["wire_bytes"] = wire_bytes
        out["events"] = events
        out["last_total"] = last_total
        out["last_phase"] = last_phase


def measure_viewers_20(
    browser,
    ultra_src: pathlib.Path,
    shim_dir: pathlib.Path,
    asset_cache: pathlib.Path,
    stub_port: int,
) -> dict:
    cfg = {
        "n_hosts": 60,
        "init_links": 8000,
        "burst_steps": 10,
        "leaks_per_step": 25,
        "step_interval": 0.5,
        "unchanged_pause": 1.0,
        "n_cse_thumbs": 36,
        "n_gallery": 12,
    }
    tmp, ultra_dir, cfg_path, marker_path = _prep_burst_dir(ultra_src, asset_cache, cfg)
    proc = err_fh = pids_file = proxy = ctx = None
    non_loopback = []
    stop_ev = threading.Event()
    threads = []
    try:
        proc, err_fh, pids_file, stats_path, proxy, raw_base = _start_rt_server(
            ultra_dir, shim_dir, stub_port, scan_enabled=True, burst_cfg=cfg_path
        )
        sp = urllib.parse.urlsplit(raw_base)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx.add_init_script(RT_CLIENT_INIT_JS)
        page = ctx.new_page()
        _attach_page_guards(ctx, page, non_loopback, False)

        req = urllib.request.Request(
            f"{raw_base}/api/scan",
            data=json.dumps({"handle": "janedoee", "aliases": ["jdoeex"], "no_variations": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        slug = json.loads(urllib.request.urlopen(req, timeout=10).read())["slug"]
        page.goto(f"{proxy.base_url}/s/{slug}", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_function("() => document.querySelectorAll('#groups details.lg').length >= 20", timeout=30000)

        # Spawn 19 additional concurrent real SSE viewers
        v_outs = [{} for _ in range(19)]
        for i in range(19):
            t = threading.Thread(
                target=_sse_viewer_worker,
                args=("127.0.0.1", sp.port, f"/api/stream?job={slug}", stop_ev, v_outs[i]),
                daemon=True,
            )
            t.start()
            threads.append(t)
        time.sleep(0.3)

        cpu0 = _proc_cpu_ms(proc.pid)
        st0 = _read_rt_stats(proc.pid, stats_path)
        t0 = time.monotonic()

        page.wait_for_function("() => document.body.classList.contains('phase-done')", timeout=60000)
        page.wait_for_timeout(800)

        elapsed_s = max(0.1, time.monotonic() - t0)
        cpu_ms = round(_proc_cpu_ms(proc.pid) - cpu0, 2)
        st_diff = _diff_stats(st0, _read_rt_stats(proc.pid, stats_path))
        stop_ev.set()
        for t in threads:
            t.join(timeout=2)

        final_total = page.evaluate(
            "() => parseInt(String((document.getElementById('h_leaks')||{}).textContent||'').replace(/[^0-9]/g,''),10)||0"
        )
        ok_viewers = 1 + sum(1 for v in v_outs if v.get("last_total") == final_total and v.get("last_phase") == "done")
        total_wire = sum(v.get("wire_bytes", 0) for v in v_outs)
        ticks = max(1, st_diff.get("build_report_live_calls", 0))

        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")

        return {
            "viewers": 20,
            "viewers_reached_final": ok_viewers,
            "final_total": final_total,
            "elapsed_s": round(elapsed_s, 2),
            "server_cpu_ms": cpu_ms,
            "server_cpu_pct": round(cpu_ms / (elapsed_s * 10.0), 1),
            "producer_ticks": st_diff.get("build_report_live_calls", 0),
            "crawl_file_opens": st_diff.get("crawl_file_opens", 0),
            "crawl_reads_per_tick": round(st_diff.get("crawl_file_opens", 0) / ticks, 3),
            "hub_snapshot_calls": st_diff.get("hub_snapshot_calls", 0),
            "stream_new_media_calls": st_diff.get("stream_new_media_calls", 0),
            "sse_wire_bytes_19_viewers": total_wire,
        }
    finally:
        stop_ev.set()
        for t in threads:
            t.join(timeout=1)
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if proxy is not None:
            proxy.stop()
        if proc is not None:
            stop_proc(proc, err_fh, pids_file=pids_file)
        tmp.cleanup()


# ---------------------------------------------------------------------------
# Scenario 5 & 6: idle_finished & hidden_finished (60 s default)
# ---------------------------------------------------------------------------
def measure_finished_idle_or_hidden(
    browser,
    ultra_dir: pathlib.Path,
    shim_dir: pathlib.Path,
    stub_port: int,
    vp_name: str,
    vp_size: dict,
    throttle: bool,
    idle_s: int,
    hide_tab: bool,
    shot_dir: pathlib.Path | None = None,
) -> dict:
    proc = err_fh = pids_file = proxy = ctx = None
    non_loopback = []
    try:
        proc, err_fh, pids_file, stats_path, proxy, _ = _start_rt_server(
            ultra_dir, shim_dir, stub_port, scan_enabled=False
        )
        ctx = browser.new_context(viewport=vp_size)
        ctx.add_init_script(RT_CLIENT_INIT_JS)
        page = ctx.new_page()
        cdp = _attach_page_guards(ctx, page, non_loopback, throttle)

        page.goto(f"{proxy.base_url}/s/whaleRep0001", wait_until="domcontentloaded", timeout=45000)
        # Wait for report counts + 40 gallery reveal (40 * 130ms = 5.2s) + card popup (1.5s)
        page.wait_for_function(
            """() => document.body.classList.contains('phase-done')
                && document.querySelectorAll('#groups details.lg').length >= 60
                && document.querySelectorAll('#shotgrid .shot').length >= 40""",
            timeout=45000,
        )
        page.wait_for_timeout(1500)
        if page.locator("#cardpop.show").count() > 0:
            page.click("#cardclose")
            page.wait_for_timeout(200)

        if shot_dir is not None and not hide_tab:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"idle-whale-{vp_name}.png"))

        if hide_tab:
            page.evaluate("window.__RT.setHidden(true)")
            page.wait_for_timeout(200)

        epoch_name = "hidden" if hide_tab else "idle"
        proxy.set_epoch(epoch_name)
        cpu0 = _proc_cpu_ms(proc.pid)
        st0 = _read_rt_stats(proc.pid, stats_path)
        traces = _start_trace(cdp)
        page.evaluate(f"window.__RT.reset({json.dumps(epoch_name)})")
        t0 = time.monotonic()

        page.wait_for_timeout(idle_s * 1000)

        rt_snap = page.evaluate("window.__RT.snapshot()")
        trace_res = _stop_trace(cdp, page, traces)
        elapsed_s = max(0.1, time.monotonic() - t0)
        cpu_ms = round(_proc_cpu_ms(proc.pid) - cpu0, 2)
        st_diff = _diff_stats(st0, _read_rt_stats(proc.pid, stats_path))
        net_sum = _summarize_records(proxy.snapshot_records(), epoch=epoch_name)
        polls, polls_by_route = _poll_count_from_summary(net_sum)
        media_reqs = int((net_sum["by_route"].get("/media") or {}).get("reqs", 0))
        sse_pings = int((net_sum["sse_events"].get("/api/stream [:ping]") or {}).get("count", 0))

        if hide_tab:
            page.evaluate("window.__RT.setHidden(false)")
            page.wait_for_timeout(150)

        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")

        scale = 60.0 / elapsed_s
        return {
            "mode": epoch_name,
            "viewport": vp_name,
            "idle_s": round(elapsed_s, 1),
            "polls": polls,
            "polls_per_min": round(polls * scale, 1),
            "polls_by_route": polls_by_route,
            "media_reqs": media_reqs,
            "total_http_reqs": net_sum["total_reqs"],
            "wire_bytes": net_sum["total_wire_bytes"],
            "sse_pings": sse_pings,
            "dom_writes": rt_snap["total_dom_commits"],
            "dom_mutations": rt_snap["dom_mutations"],
            "dom_nodes_touched": rt_snap["dom_nodes_touched"],
            "rows_rebuilt": rt_snap["rows_rebuilt"],
            "rows_rebuilt_by_container": rt_snap["rows_rebuilt_by_container"],
            "timers_fired": rt_snap["timers_fired"],
            "settimeout_fired": rt_snap["settimeout_fired"],
            "setinterval_fired": rt_snap["setinterval_fired"],
            "raf_fired": rt_snap["raf_fired"],
            "forced_layouts": trace_res["forced_layouts"],
            "long_tasks": rt_snap["long_tasks"],
            "server_cpu_ms": cpu_ms,
            "producer_ticks": st_diff.get("build_report_live_calls", 0),
            "crawl_file_opens": st_diff.get("crawl_file_opens", 0),
            "mega_file_opens": st_diff.get("mega_file_opens", 0),
            "hub_snapshot_calls": st_diff.get("hub_snapshot_calls", 0),
        }
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if proxy is not None:
            proxy.stop()
        if proc is not None:
            stop_proc(proc, err_fh, pids_file=pids_file)


# ---------------------------------------------------------------------------
# All 5 Mandatory Failure Cases (every PR must pass vs fresh page load)
# ---------------------------------------------------------------------------
def run_failure_cases(
    browser,
    ultra_src: pathlib.Path,
    shim_dir: pathlib.Path,
    asset_cache: pathlib.Path,
    stub_port: int,
) -> dict:
    results = {}

    # 1. SSE stream dropped and resumed in the middle of a burst
    r1 = measure_sse_reconnect(browser, ultra_src, shim_dir, asset_cache, stub_port)
    results["sse_drop_mid_burst"] = {"pass": r1["matches_fresh_load"], "diffs": r1["diffs"], "detail": r1}

    # 2. Server restart during a scan
    cfg_restart = {
        "n_hosts": 15, "init_links": 120, "burst_steps": 4, "leaks_per_step": 25,
        "step_interval": 0.35, "unchanged_pause": 0.0, "n_cse_thumbs": 12, "n_gallery": 6,
        "hold_before_exit": 12.0,
    }
    tmp2, udir2, cfg2, m2 = _prep_burst_dir(ultra_src, asset_cache, cfg_restart)
    p2a = ef2a = pf2a = p2b = ef2b = pf2b = proxy2 = ctx2 = None
    try:
        p2a, ef2a, pf2a, _, proxy2, raw2a = _start_rt_server(udir2, shim_dir, stub_port, True, cfg2)
        ctx2 = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx2.add_init_script(RT_CLIENT_INIT_JS)
        page2 = ctx2.new_page()
        req = urllib.request.Request(
            f"{raw2a}/api/scan",
            data=json.dumps({"handle": "janedoee", "aliases": ["jdoeex"], "no_variations": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        slug2 = json.loads(urllib.request.urlopen(req, timeout=10).read())["slug"]
        page2.goto(f"{proxy2.base_url}/s/{slug2}", wait_until="domcontentloaded", timeout=30000)
        page2.wait_for_function("() => document.querySelectorAll('#groups details.lg').length >= 10", timeout=30000)
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if any(m.get("event") == "hold_ready" for m in _read_markers(m2)):
                break
            page2.wait_for_timeout(100)

        # Kill server mid-scan and restart on same udir2 (retarget proxy)
        proxy2.drop_sse("/api/")
        stop_proc(p2a, ef2a, pids_file=pf2a)
        p2a = None
        time.sleep(0.3)
        p2b, ef2b, pf2b, _, proxy2b, raw2b = _start_rt_server(udir2, shim_dir, stub_port, True, cfg2)
        proxy2b.stop()
        proxy2.set_target("127.0.0.1", urllib.parse.urlsplit(raw2b).port)

        # Wait for open tab to reconnect and settle to done (rebuilt from disk)
        page2.wait_for_function(
            "() => document.body.classList.contains('phase-done') && !(document.getElementById('statusbadge')?.textContent || '').includes('reconnecting')",
            timeout=30000,
        )
        page2.wait_for_timeout(800)
        act2 = _extract_page_state(page2, "site01.example")

        fctx = browser.new_context(viewport={"width": 1440, "height": 900})
        try:
            fp = fctx.new_page()
            fp.goto(f"{proxy2.base_url}/s/{slug2}", wait_until="domcontentloaded", timeout=30000)
            fp.wait_for_function("() => document.body.classList.contains('phase-done')", timeout=20000)
            fp.wait_for_timeout(600)
            fr2 = _extract_page_state(fp, "site01.example")
        finally:
            fctx.close()
        diffs2 = _compare_page_states(act2, fr2, "server_restart")
        results["server_restart_during_scan"] = {"pass": len(diffs2) == 0, "diffs": diffs2}
    except Exception as e:
        results["server_restart_during_scan"] = {"pass": False, "diffs": [str(e)]}
    finally:
        if ctx2 is not None:
            try:
                ctx2.close()
            except Exception:
                pass
        if proxy2 is not None:
            proxy2.stop()
        if p2a is not None:
            stop_proc(p2a, ef2a, pids_file=pf2a)
        if p2b is not None:
            stop_proc(p2b, ef2b, pids_file=pf2b)
        tmp2.cleanup()

    # 3. Tab hidden during the scan and shown after it ended
    # 4. Viewer who joins late (run against same scan!)
    cfg34 = {
        "n_hosts": 20, "init_links": 120, "burst_steps": 8, "leaks_per_step": 25,
        "step_interval": 0.4, "unchanged_pause": 0.0, "n_cse_thumbs": 18, "n_gallery": 8,
    }
    tmp3, udir3, cfg3, m3 = _prep_burst_dir(ultra_src, asset_cache, cfg34)
    p3 = ef3 = pf3 = proxy3 = ctx3 = late_ctx = None
    try:
        p3, ef3, pf3, _, proxy3, raw3 = _start_rt_server(udir3, shim_dir, stub_port, True, cfg3)
        ctx3 = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx3.add_init_script(RT_CLIENT_INIT_JS)
        page3 = ctx3.new_page()
        req = urllib.request.Request(
            f"{raw3}/api/scan",
            data=json.dumps({"handle": "janedoee", "aliases": ["jdoeex"], "no_variations": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        slug3 = json.loads(urllib.request.urlopen(req, timeout=10).read())["slug"]
        page3.goto(f"{proxy3.base_url}/s/{slug3}", wait_until="domcontentloaded", timeout=30000)
        page3.wait_for_function("() => document.querySelectorAll('#groups details.lg').length >= 5", timeout=30000)

        # Open site01.example BEFORE hiding to ensure open group also refreshes when shown!
        page3.locator('#groups details[data-dom="site01.example"] summary').first.click()
        page3.wait_for_timeout(300)

        # Hide tab while scan is running
        page3.evaluate("window.__RT.setHidden(true)")

        # Wait until mid-scan (step 4), then join late with viewer #2
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if any(m.get("event") == "burst" and m.get("step", 0) >= 4 for m in _read_markers(m3)):
                break
            page3.wait_for_timeout(100)

        late_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        late_ctx.add_init_script(RT_CLIENT_INIT_JS)
        late_page = late_ctx.new_page()
        late_page.goto(f"{proxy3.base_url}/s/{slug3}", wait_until="domcontentloaded", timeout=30000)

        # Wait for scan to finish completely on server
        while time.monotonic() < deadline + 20.0:
            st = json.loads(urllib.request.urlopen(f"{raw3}/api/state?job={slug3}", timeout=5).read())
            if not (st.get("scan") or {}).get("running") and (st.get("report") or {}).get("phase") == "done":
                break
            time.sleep(0.2)
        time.sleep(1.0)

        # Now bring hidden tab back to foreground
        page3.evaluate("window.__RT.setHidden(false)")
        page3.wait_for_function(
            "() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot img[src^=\"/asset\"]').length >= 8",
            timeout=25000,
        )
        page3.wait_for_timeout(600)

        late_page.wait_for_function(
            "() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot img[src^=\"/asset\"]').length >= 8",
            timeout=25000,
        )
        late_page.wait_for_timeout(600)

        hid_state = _extract_page_state(page3, "site01.example")
        late_state = _extract_page_state(late_page, "site01.example")

        fctx3 = browser.new_context(viewport={"width": 1440, "height": 900})
        try:
            fp3 = fctx3.new_page()
            fp3.goto(f"{proxy3.base_url}/s/{slug3}", wait_until="domcontentloaded", timeout=30000)
            fp3.wait_for_function(
                "() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot img[src^=\"/asset\"]').length >= 8",
                timeout=25000,
            )
            fp3.wait_for_timeout(600)
            fr3 = _extract_page_state(fp3, "site01.example")
        finally:
            fctx3.close()

        d_hid = _compare_page_states(hid_state, fr3, "hidden_during_scan")
        d_late = _compare_page_states(late_state, fr3, "late_joiner")
        results["hidden_during_scan"] = {"pass": len(d_hid) == 0, "diffs": d_hid}
        results["late_joiner"] = {"pass": len(d_late) == 0, "diffs": d_late}
    except Exception as e:
        results.setdefault("hidden_during_scan", {"pass": False, "diffs": [str(e)]})
        results.setdefault("late_joiner", {"pass": False, "diffs": [str(e)]})
    finally:
        for c in (ctx3, late_ctx):
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        if proxy3 is not None:
            proxy3.stop()
        if p3 is not None:
            stop_proc(p3, ef3, pids_file=pf3)
        tmp3.cleanup()

    # 5. Second scan started from another tab (finished report notices in sessions panel + parity)
    cfg5 = {
        "n_hosts": 12, "init_links": 80, "burst_steps": 4, "leaks_per_step": 25,
        "step_interval": 0.3, "unchanged_pause": 0.0, "n_cse_thumbs": 12, "n_gallery": 6,
    }
    tmp5, udir5, cfg5_p, _ = _prep_burst_dir(ultra_src, asset_cache, cfg5)
    populate_demo_and_whale(udir5, asset_cache)
    p5 = ef5 = pf5 = proxy5 = ctx5 = None
    try:
        p5, ef5, pf5, _, proxy5, _ = _start_rt_server(
            udir5, shim_dir, stub_port, scan_enabled=True, burst_cfg=cfg5_p,
            extra_args=["--prefix", "webscans/webscan_demo"],
        )
        ctx5 = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx5.add_init_script(RT_CLIENT_INIT_JS)
        # Tab A: finished report on --prefix / (shows sessions panel!)
        tab_a = ctx5.new_page()
        tab_a.goto(f"{proxy5.base_url}/", wait_until="domcontentloaded", timeout=30000)
        tab_a.wait_for_function("() => document.body.classList.contains('phase-done')", timeout=25000)
        tab_a.wait_for_selector("#sesslist .sessrow", timeout=15000)
        a_before = tab_a.evaluate("() => document.getElementById('h_leaks')?.textContent || ''")

        # Tab B: starts a second scan from /
        tab_b = ctx5.new_page()
        tab_b.goto(f"{proxy5.base_url}/", wait_until="domcontentloaded", timeout=30000)
        tab_b.wait_for_selector("#newscanbtn:visible", timeout=15000)
        if tab_b.locator("#cardpop.show").count() > 0:
            tab_b.click("#cardclose")
            tab_b.wait_for_timeout(120)
        tab_b.click("#newscanbtn")
        tab_b.wait_for_selector("#scanhandle:visible", timeout=10000)
        tab_b.fill("#scanhandle", "janedoee")
        tab_b.click("#optnovar")
        tab_b.click("#scango")
        tab_b.wait_for_function(
            "() => /^\\/s\\/[A-Za-z0-9_-]{6,24}$/.test(location.pathname)",
            timeout=15000,
        )
        slug_b = tab_b.evaluate("() => location.pathname.slice(3)")

        # Tab A's sessions panel MUST notice the new scan!
        tab_a.wait_for_selector(f'#sesslist .sessrow[data-slug="{slug_b}"]', timeout=15000)
        a_after = tab_a.evaluate("() => document.getElementById('h_leaks')?.textContent || ''")

        tab_b.wait_for_function(
            "() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot img[src^=\"/asset\"]').length >= 6",
            timeout=35000,
        )
        tab_b.wait_for_timeout(600)
        b_state = _extract_page_state(tab_b, "site01.example")

        fctx5 = browser.new_context(viewport={"width": 1440, "height": 900})
        try:
            fp5 = fctx5.new_page()
            fp5.goto(f"{proxy5.base_url}/s/{slug_b}", wait_until="domcontentloaded", timeout=30000)
            fp5.wait_for_function(
                "() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot img[src^=\"/asset\"]').length >= 6",
                timeout=25000,
            )
            fp5.wait_for_timeout(600)
            fr5 = _extract_page_state(fp5, "site01.example")
        finally:
            fctx5.close()

        diffs5 = _compare_page_states(b_state, fr5, "second_scan_tab_b")
        if a_before != a_after:
            diffs5.append(f"tab_a_corrupted: {a_before!r} -> {a_after!r}")
        results["second_scan_other_tab"] = {"pass": len(diffs5) == 0, "diffs": diffs5, "slug": slug_b}
    except Exception as e:
        results["second_scan_other_tab"] = {"pass": False, "diffs": [str(e)]}
    finally:
        if ctx5 is not None:
            try:
                ctx5.close()
            except Exception:
                pass
        if proxy5 is not None:
            proxy5.stop()
        if p5 is not None:
            stop_proc(p5, ef5, pids_file=pf5)
        tmp5.cleanup()

    results["all_pass"] = all(v.get("pass") for k, v in results.items() if isinstance(v, dict))
    return results


def _agg_runs(runs: list[dict], num_keys: list[str]) -> dict:
    out = {"runs": len(runs)}
    for k in num_keys:
        vals = [r.get(k) for r in runs if isinstance(r.get(k), (int, float))]
        if vals:
            out[k] = {"median": round(statistics.median(vals), 2), "worst": round(max(vals), 2)}
    return out


def _print_scoreboard(res: dict) -> None:
    print("\n================ ULTRA NRT SCOREBOARD ================")
    for side, data in res.get("sides", {}).items():
        print(f"\n--- Side: {side} ---")
        for flow in ("burst_50ps", "whale_stream"):
            for vp, runs in (data.get(flow) or {}).items():
                if not runs:
                    continue
                r = runs[0]
                med_c = statistics.median(x["commits_per_frame_max"] for x in runs)
                med_mt = statistics.median(x["ms_per_event"] for x in runs)
                max_mt = max(x["ms_per_event"] for x in runs)
                unch = (r.get("unchanged_window") or {}).get("rows_rebuilt", "?")
                print(
                    f"  {flow:12s} [{vp:7s}] commits/frame max={med_c:.0f} | main_ms/ev med={med_mt:.2f} max={max_mt:.2f} "
                    f"(js={r['script_ms_per_event']:.2f} layout={r['layout_style_ms_per_event']:.2f} paint={r['paint_ms_per_event']:.2f} raf={r['raf_ms_total']:.0f}ms) | "
                    f"nodes/ev={r['dom_nodes_per_event']} | rows_rebuilt={r['rows_rebuilt']} (unchanged={unch}) | "
                    f"forced_layouts={r['forced_layouts']} | long_tasks={r['long_tasks']} (max={r['longest_block_ms']}ms) | "
                    f"timers={r['timers_fired']} | polls={r['polls']} | leak_vis_p50={r['leak_visible_p50_ms']}ms max={r['leak_visible_max_ms']}ms | "
                    f"srv_cpu={r['server_cpu_ms']}ms ({r['server_cpu_pct']}%) | crawl_reads/tick={r['crawl_reads_per_tick']}"
                )
        if data.get("sse_reconnect"):
            r = data["sse_reconnect"][0]
            print(
                f"  sse_reconnect          wire={r['reconnect_wire_bytes']}B (stream={r['stream_wire_bytes']}B) | "
                f"snaps_resent={r['snapshots_resent']} assets_resent={r['assets_resent']} scan_snaps={r['scan_snapshots_resent']} | "
                f"last_event_id={r['sent_last_event_id']} | dup_log={r['duplicate_log_lines']} | badge_stuck={r['badge_stuck']} | fresh_match={r['matches_fresh_load']}"
            )
        if data.get("viewers_20"):
            r = data["viewers_20"][0]
            print(
                f"  viewers_20             ok={r['viewers_reached_final']}/20 | srv_cpu={r['server_cpu_ms']}ms ({r['server_cpu_pct']}%) | "
                f"snapshots={r['hub_snapshot_calls']} | ticks={r['producer_ticks']} | crawl_reads/tick={r['crawl_reads_per_tick']} | "
                f"wire_19v={r['sse_wire_bytes_19_viewers']}B"
            )
        for flow in ("idle_finished", "hidden_finished"):
            for vp, runs in (data.get(flow) or {}).items():
                if not runs:
                    continue
                r = runs[0]
                print(
                    f"  {flow:15s} [{vp:7s}] ({r['idle_s']}s) polls={r['polls']} ({r['polls_by_route']}) | media={r['media_reqs']} | "
                    f"dom_writes={r['dom_writes']} (muts={r['dom_mutations']}, rows={r['rows_rebuilt']}) | "
                    f"timers={r['timers_fired']} (to={r['settimeout_fired']}, iv={r['setinterval_fired']}, raf={r['raf_fired']}) | "
                    f"forced_layouts={r['forced_layouts']} | long_tasks={r['long_tasks']} | "
                    f"srv_cpu={r['server_cpu_ms']}ms | ticks={r['producer_ticks']} | crawl_opens={r['crawl_file_opens']}"
                )
        if data.get("failure_cases"):
            fc = data["failure_cases"]
            parts = [f"{k}={'PASS' if v.get('pass') else 'FAIL(' + ';'.join(v.get('diffs', []))[:80] + ')'}"
                     for k, v in fc.items() if isinstance(v, dict)]
            print("  failure_cases          " + " | ".join(parts))


def main():
    ap = argparse.ArgumentParser(description="Repeatable real-time runtime benchmark for ultra/ (NRT).")
    ap.add_argument("--runs", type=int, default=1, help="Interleaved runs per side (default 1; use 2+ for PRs)")
    ap.add_argument("--idle-s", type=int, default=60, help="Seconds for idle_finished and hidden_finished (default 60)")
    ap.add_argument("--flows", default="burst_50ps,whale_stream,sse_reconnect,viewers_20,idle_finished,hidden_finished,failure_cases",
                    help="Comma-separated flow names")
    ap.add_argument("--viewport", choices=["all", "desktop", "phone"], default="all")
    ap.add_argument("--compare-ultra", default=None, help="Path to baseline ultra/ dir for interleaved A/B")
    ap.add_argument("--out", default=None, help="Write JSON results here")
    ap.add_argument("--screenshots", default=None, help="Save screenshots here")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # run the finally blocks: no server or temp dir left
    want = [x.strip() for x in args.flows.split(",") if x.strip()]
    vps = [v for v in VIEWPORTS if args.viewport == "all" or v[0] == args.viewport]
    sides = [("base", pathlib.Path(args.compare_ultra).resolve()), ("pr", ULTRA_SRC)] if args.compare_ultra else [("current", ULTRA_SRC)]
    order = []
    for r in range(args.runs):
        seq = list(sides) if (r % 2 == 0) else list(reversed(sides))
        order.extend(seq)

    with tempfile.TemporaryDirectory(prefix="ultra-nrt-root-") as root_tmp:
        root_p = pathlib.Path(root_tmp)
        shim_dir = root_p / "shim"
        bin_dir = root_p / "bin"
        asset_cache = root_p / "assets"
        write_rt_sitecustomize(shim_dir, bin_dir=bin_dir)
        stub_srv, stub_port = start_stub_server(asset_cache)

        # Prepare whale fixture dir per side (for idle_finished & hidden_finished)
        whale_dirs = {}
        for sname, ssrc in sides:
            d = root_p / f"whale-{sname}"
            copy_ultra_tree(ssrc, d)
            populate_demo_and_whale(d, asset_cache)
            whale_dirs[sname] = d

        out = {
            "loadavg_start": read_loadavg(),
            "idle_s": args.idle_s,
            "runs": args.runs,
            "flows": want,
            "sides": {sname: {} for sname, _ in sides},
        }
        shot_root = pathlib.Path(args.screenshots) if args.screenshots else None

        try:
            with sync_playwright() as pw:
                browser = _launch_browser(pw)
                try:
                    burst_cfg = {
                        "n_hosts": 30, "init_links": 150, "burst_steps": 10, "leaks_per_step": 25,
                        "step_interval": 0.5, "unchanged_pause": 1.6, "n_cse_thumbs": 36, "n_gallery": 12,
                    }
                    whale_cfg = {
                        "n_hosts": 60, "init_links": 8000, "burst_steps": 8, "leaks_per_step": 25,
                        "step_interval": 0.5, "unchanged_pause": 1.6, "n_cse_thumbs": 36, "n_gallery": 40,
                    }

                    for sname, ssrc in order:
                        sd = out["sides"][sname]
                        s_shot = (shot_root / sname) if shot_root else None

                        if "burst_50ps" in want:
                            for vp_name, vp_size, throttle in vps:
                                print(f"[{sname}] running burst_50ps ({vp_name})...", flush=True)
                                r = measure_stream_scenario(
                                    browser, ssrc, shim_dir, asset_cache, stub_port,
                                    vp_name, vp_size, throttle, burst_cfg, shot_dir=s_shot, name="burst_50ps",
                                )
                                sd.setdefault("burst_50ps", {}).setdefault(vp_name, []).append(r)

                        if "whale_stream" in want:
                            for vp_name, vp_size, throttle in vps:
                                print(f"[{sname}] running whale_stream ({vp_name})...", flush=True)
                                r = measure_stream_scenario(
                                    browser, ssrc, shim_dir, asset_cache, stub_port,
                                    vp_name, vp_size, throttle, whale_cfg, shot_dir=s_shot, name="whale_stream",
                                )
                                sd.setdefault("whale_stream", {}).setdefault(vp_name, []).append(r)

                        if "sse_reconnect" in want:
                            print(f"[{sname}] running sse_reconnect...", flush=True)
                            r = measure_sse_reconnect(browser, ssrc, shim_dir, asset_cache, stub_port)
                            sd.setdefault("sse_reconnect", []).append(r)

                        if "viewers_20" in want:
                            print(f"[{sname}] running viewers_20...", flush=True)
                            r = measure_viewers_20(browser, ssrc, shim_dir, asset_cache, stub_port)
                            sd.setdefault("viewers_20", []).append(r)

                        idle_jobs = []
                        if "idle_finished" in want:
                            for vp_name, vp_size, throttle in vps:
                                idle_jobs.append(("idle_finished", vp_name, vp_size, throttle, False, s_shot))
                        if "hidden_finished" in want:
                            idle_jobs.append(("hidden_finished", "desktop", {"width": 1440, "height": 900}, False, True, None))

                        if idle_jobs:
                            print(f"[{sname}] running {len(idle_jobs)} idle/hidden job(s) ({args.idle_s}s)...", flush=True)
                        if len(idle_jobs) > 1 and args.idle_s >= 15:
                            def _run_idle_job(job):
                                fl, vn, vs, thr, hid, sdir = job
                                with sync_playwright() as pw_i:
                                    br_i = _launch_browser(pw_i)
                                    try:
                                        res_i = measure_finished_idle_or_hidden(
                                            br_i, whale_dirs[sname], shim_dir, stub_port,
                                            vn, vs, thr, args.idle_s, hid, shot_dir=sdir,
                                        )
                                        return fl, vn, res_i
                                    finally:
                                        br_i.close()

                            with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(idle_jobs))) as ex:
                                for fl, vn, res_i in ex.map(_run_idle_job, idle_jobs):
                                    sd.setdefault(fl, {}).setdefault(vn, []).append(res_i)
                        else:
                            for fl, vn, vs, thr, hid, sdir in idle_jobs:
                                res_i = measure_finished_idle_or_hidden(
                                    browser, whale_dirs[sname], shim_dir, stub_port,
                                    vn, vs, thr, args.idle_s, hid, shot_dir=sdir,
                                )
                                sd.setdefault(fl, {}).setdefault(vn, []).append(res_i)

                    if "failure_cases" in want:
                        for sname, ssrc in sides:
                            print(f"[{sname}] running 5 failure cases...", flush=True)
                            out["sides"][sname]["failure_cases"] = run_failure_cases(
                                browser, ssrc, shim_dir, asset_cache, stub_port
                            )
                finally:
                    browser.close()
        finally:
            stub_srv.stop()

        out["loadavg_end"] = read_loadavg()
        _print_scoreboard(out)
        if args.out:
            p = pathlib.Path(args.out)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(out, indent=2), encoding="utf-8")
            print(f"\nWrote {p}")


if __name__ == "__main__":
    main()
