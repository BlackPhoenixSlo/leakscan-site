#!/usr/bin/env python3
"""Repeatable long-running soak & leak benchmark for ultra/ (NH4).

Reuses tools/ultra_bench_common.py, tools/bench_ultra.py, and tools/bench_ultra_rt.py.
Loopback-only (127.0.0.1), synthetic fixtures only (janedoee / *.example), no .env.

Sections:
  (a1) real_lifecycle: REAL pipeline_steps.py + leak_scanner/leak_crawler against local stub:
       - 1 full scan (output fingerprint, stub request count & peak/s, scratch leftovers)
       - cancel at queued, phase 1 (scan), phase 2 (crawl) + delete while running with SSE viewer
       - checks 0 leaked subprocesses/threads/FDs/tmp/scratch files, next scan starts cleanly
  (a2) server_soak: 110+ finished scans pre-populated on disk (demo + whale + 108 history),
       100 stubbed scans (mix of complete, cancel, delete) + 1,000 report opens + 100 SSE viewer
       join/drops + Last-Event-ID reconnect after eviction:
       - tracks RSS, OS threads, open FDs, sessions/events/seen/caches in memory, disk scratch,
         and request p95 + max across warm vs post-soak, plus eviction rebuild parity
  (b1) page_2h_sim: 2 hours of compressed scan events on a live /s/<slug> page (Chromium):
       - tracks post-GC JS heap, DOM nodes, JS event listeners, active timers, scanlog size
  (b2) page_20_scans: 20 consecutive scans started via the UI without page reload (Chromium):
       - tracks post-GC JS heap, DOM nodes, JS event listeners, active timers, active blob URLs,
         container row counts (#toplist, #feed, #gstrip, #shotgrid, #groups), cancel button state

Usage (on jaka, inside suite-slot):
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_soak.py --out /tmp/nh4-base.json
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_soak.py --compare-ultra base-ultra --runs 2
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import gzip
import hashlib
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
import urllib.error
import urllib.parse
import urllib.request
import zlib

_TOOLS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from ultra_bench_common import (
    BaseStubServer,
    ROOT,
    copy_ultra_tree,
    diff_outputs,
    free_port,
    kill_recorded_pgrps,
    make_synthetic_jpeg,
    output_fingerprint,
    start_ultra_server as _start_ultra_server_common,
    stop_ultra_server as stop_proc,
    write_sitecustomize,
)
from bench_ultra import (
    ULTRA_SRC,
    populate_demo_and_whale,
    read_loadavg,
    start_stub_server,
    write_stub_detection_map,
)
from bench_ultra_rt import SYNTH_PIPELINE_SRC, _launch_browser


# ---------------------------------------------------------------------------
# In-process server introspection shim (loaded ONLY in bench temp shim_dir)
# ---------------------------------------------------------------------------
SOAK_SHIM_EXTRA = r'''
_SOAK_PROBE_PATH = os.environ.get("ULTRA_SOAK_PROBE_PATH") or ""
if _SOAK_PROBE_PATH:
    import signal as _sig
    import threading as _th

    _soak_handler_cls = [None]
    import http.server as _hs
    _orig_srv_init = _hs.ThreadingHTTPServer.__init__

    def _soak_srv_init(self, server_address, RequestHandlerClass, *a, **kw):
        _soak_handler_cls[0] = RequestHandlerClass
        return _orig_srv_init(self, server_address, RequestHandlerClass, *a, **kw)

    _hs.ThreadingHTTPServer.__init__ = _soak_srv_init

    def _extract_handler_caches():
        out = {}
        hcls = _soak_handler_cls[0]
        if hcls is None:
            return out
        for fn_name in ("do_GET", "_sse", "_domain_links", "_replay_media"):
            fn = getattr(hcls, fn_name, None)
            if fn is None:
                continue
            code = getattr(fn, "__code__", None)
            cl = getattr(fn, "__closure__", None)
            if not code or not cl:
                continue
            for name, cell in zip(code.co_freevars, cl):
                try:
                    val = cell.cell_contents
                except ValueError:
                    continue
                if name in (
                    "static_files", "_boot_cache", "_state_cache", "_replay_cache",
                    "_domlinks_cache", "_sse_state_cache", "_sse_batch_cache",
                    "_sse_snap_cache", "_sse_slug_locks", "_sessions_cache",
                    "_assets_ser_cache",
                ):
                    if isinstance(val, dict):
                        out[name] = len(val)
        return out

    def _cache_bytes(d):
        tot = 0
        try:
            for v in list(d.values()):
                if isinstance(v, tuple) and len(v) >= 2 and isinstance(v[1], (bytes, bytearray)):
                    tot += len(v[1])
                elif isinstance(v, (bytes, bytearray)):
                    tot += len(v)
        except Exception:
            pass
        return tot

    def _soak_dump(*_a):
        try:
            m = sys.modules.get("__main__")
            if m is None:
                return
            sessions = getattr(m, "SESSIONS", {})
            slock = getattr(m, "SESSIONS_LOCK", None)
            if slock is not None:
                with slock:
                    slist = list(sessions.values())
            else:
                slist = list(sessions.values())
            landing = getattr(m, "LANDING", None)
            all_s = slist + ([landing] if landing is not None else [])

            ev_cnt = 0
            seen_cnt = 0
            wkc_cnt = 0
            sc_ev_cnt = 0
            running_cnt = 0
            viewers_cnt = 0
            prods_alive = 0
            for s in all_s:
                hub = getattr(s, "hub", None)
                if hub is not None:
                    ev_cnt += len(getattr(hub, "recent", ()) or ())
                    seen_cnt += len(getattr(hub, "_seen", ()) or ()) + len(getattr(hub, "_seen_norm", ()) or ())
                    wkc_cnt += len(getattr(hub, "_wall_keep_cache", ()) or ())
                sc = getattr(s, "scan", None)
                if sc is not None:
                    sc_ev_cnt += len(getattr(sc, "events", ()) or ())
                    if getattr(sc, "running", False):
                        running_cnt += 1
                viewers_cnt += int(getattr(s, "viewers", 0) or 0)
                prod = getattr(s, "_producer", None)
                if prod is not None and prod.is_alive():
                    prods_alive += 1

            caches = {}
            for cname in (
                "_CSE_CACHE", "_MEGA_CACHE", "_CAT_CACHE", "_REP_CACHE",
                "_CRAWL_REP_CACHE", "_LINKS_CACHE", "_crawl_cache",
                "_thumb_cache", "_media_cache", "_SIDECAR_CACHE",
            ):
                obj = getattr(m, cname, None)
                if isinstance(obj, dict):
                    caches[cname] = len(obj)
            caches.update(_extract_handler_caches())

            th_by_target = {}
            for t in _th.enumerate():
                tgt = getattr(t, "_target", None)
                tname = getattr(tgt, "__name__", None) or t.name.split("-")[0]
                th_by_target[tname] = th_by_target.get(tname, 0) + 1

            snap = {
                "ts": time.time(),
                "sessions_in_mem": len(slist),
                "sessions_running": running_cnt,
                "sessions_viewers": viewers_cnt,
                "producers_alive": prods_alive,
                "events_in_mem": ev_cnt,
                "seen_urls_in_mem": seen_cnt,
                "wall_keep_cache_entries": wkc_cnt,
                "scan_events_in_mem": sc_ev_cnt,
                "thumb_cache_bytes": _cache_bytes(getattr(m, "_thumb_cache", {})),
                "media_cache_bytes": _cache_bytes(getattr(m, "_media_cache", {})),
                "caches": caches,
                "threads_py": _th.active_count(),
                "threads_by_target": th_by_target,
            }
            tmp = f"{_SOAK_PROBE_PATH}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(snap, fh)
            os.replace(tmp, _SOAK_PROBE_PATH)
        except Exception:
            pass

    if hasattr(_sig, "SIGUSR1"):
        try:
            _sig.signal(_sig.SIGUSR1, _soak_dump)
        except Exception:
            pass
'''


def write_soak_sitecustomize(shim_dir: pathlib.Path, bin_dir: pathlib.Path | None = None) -> None:
    write_sitecustomize(shim_dir, bin_dir=bin_dir)
    p = shim_dir / "sitecustomize.py"
    p.write_text(p.read_text(encoding="utf-8") + "\n" + SOAK_SHIM_EXTRA, encoding="utf-8")


# ---------------------------------------------------------------------------
# OS-level process & filesystem inspection (Linux /proc, graceful fallback)
# ---------------------------------------------------------------------------
def _proc_status(pid: int) -> dict:
    out = {"rss_kb": 0, "vmsize_kb": 0, "threads_os": 0}
    try:
        txt = pathlib.Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        for ln in txt.splitlines():
            if ln.startswith("VmRSS:"):
                out["rss_kb"] = int(ln.split()[1])
            elif ln.startswith("VmSize:"):
                out["vmsize_kb"] = int(ln.split()[1])
            elif ln.startswith("Threads:"):
                out["threads_os"] = int(ln.split()[1])
    except OSError:
        pass
    return out


def _proc_fds(pid: int) -> dict:
    fd_dir = pathlib.Path(f"/proc/{pid}/fd")
    counts = {"total": 0, "socket": 0, "pipe": 0, "file": 0, "other": 0}
    try:
        for e in fd_dir.iterdir():
            counts["total"] += 1
            try:
                tgt = os.readlink(e)
            except OSError:
                counts["other"] += 1
                continue
            if tgt.startswith("socket:"):
                counts["socket"] += 1
            elif tgt.startswith("pipe:"):
                counts["pipe"] += 1
            elif tgt.startswith("/"):
                counts["file"] += 1
            else:
                counts["other"] += 1
    except OSError:
        pass
    return counts


def _descendant_pids(root_pid: int) -> list[int]:
    """Return all live descendant PIDs of root_pid (via /proc/<pid>/stat)."""
    children: dict[int, list[int]] = {}
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            p = int(entry)
            try:
                txt = pathlib.Path(f"/proc/{p}/stat").read_text(encoding="utf-8")
                rest = txt.rsplit(")", 1)[1].split()
                state = rest[0]
                ppid = int(rest[1])
                if state != "Z":
                    children.setdefault(ppid, []).append(p)
            except (OSError, IndexError, ValueError):
                continue
    except OSError:
        return []
    out = []
    stack = list(children.get(root_pid, []))
    seen = {root_pid}
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        out.append(cur)
        stack.extend(children.get(cur, []))
    return out


def _leftover_pids(root_pid: int, ultra_dir: pathlib.Path) -> set[int]:
    """Descendants, unreaped children and orphans: a grandchild whose parent died hangs below init, not the server."""
    out = set(_descendant_pids(root_pid))
    here = str(ultra_dir.resolve())
    for entry in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not entry.isdigit() or int(entry) == root_pid:
            continue
        try:
            rest = pathlib.Path(f"/proc/{entry}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            if (rest[0] == "Z" and int(rest[1]) == root_pid) or os.readlink(f"/proc/{entry}/cwd") == here:
                out.add(int(entry))
        except (OSError, IndexError, ValueError):
            continue
    return out


def _probe_server(proc, probe_path: pathlib.Path, ultra_dir: pathlib.Path, tmp_dir: pathlib.Path) -> dict:
    prev_mt = probe_path.stat().st_mtime_ns if probe_path.exists() else 0
    if hasattr(signal, "SIGUSR1"):
        try:
            os.kill(proc.pid, signal.SIGUSR1)
        except OSError:
            pass
    inproc = {}
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if probe_path.exists():
            try:
                st = probe_path.stat()
                if st.st_mtime_ns > prev_mt:
                    inproc = json.loads(probe_path.read_text(encoding="utf-8"))
                    break
            except (OSError, ValueError):
                pass
        time.sleep(0.02)

    st_os = _proc_status(proc.pid)
    fds = _proc_fds(proc.pid)
    desc = _leftover_pids(proc.pid, ultra_dir)

    # Disk temp & scratch audit
    tmp_entries = [p.name for p in tmp_dir.iterdir()] if tmp_dir.exists() else []
    root_aliases = [p.name for p in ultra_dir.glob("webscan_*-aliases.txt")]
    leftover_tmps = [
        str(p.relative_to(ultra_dir))
        for p in ultra_dir.rglob("*")
        if p.is_file() and (p.name.endswith(".tmp") or ".tmp." in p.name)
    ]
    slugs_cache_bytes = (ultra_dir / "slugs_cache.json").stat().st_size if (ultra_dir / "slugs_cache.json").exists() else 0
    sidecar_count = len(list((ultra_dir / ".live_sessions").glob("*.json"))) if (ultra_dir / ".live_sessions").exists() else 0

    return {
        "rss_mb": round(st_os["rss_kb"] / 1024.0, 2),
        "threads_os": st_os["threads_os"],
        "threads_py": inproc.get("threads_py", 0),
        "threads_by_target": inproc.get("threads_by_target", {}),
        "open_fds": fds["total"],
        "fds_breakdown": fds,
        "child_procs": len(desc),
        "sessions_in_mem": inproc.get("sessions_in_mem", 0),
        "sessions_running": inproc.get("sessions_running", 0),
        "sessions_viewers": inproc.get("sessions_viewers", 0),
        "producers_alive": inproc.get("producers_alive", 0),
        "events_in_mem": inproc.get("events_in_mem", 0),
        "seen_urls_in_mem": inproc.get("seen_urls_in_mem", 0),
        "wall_keep_cache_entries": inproc.get("wall_keep_cache_entries", 0),
        "scan_events_in_mem": inproc.get("scan_events_in_mem", 0),
        "thumb_cache_kb": round(inproc.get("thumb_cache_bytes", 0) / 1024.0, 1),
        "media_cache_kb": round(inproc.get("media_cache_bytes", 0) / 1024.0, 1),
        "caches": inproc.get("caches", {}),
        "tmp_dir_entries": len(tmp_entries),
        "root_alias_leaks": len(root_aliases),
        "tmp_file_leaks": len(leftover_tmps),
        "slugs_cache_bytes": slugs_cache_bytes,
        "sidecars_on_disk": sidecar_count,
    }


def _http_get_bytes(url: str, headers: dict | None = None, timeout: float = 10.0) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return r.status, body, dict(r.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers.items())


def _http_post_json(url: str, payload: dict, timeout: float = 10.0) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


def _measure_latency_battery(base: str, sample_slug: str, n_rounds: int = 12) -> dict:
    """Measure p95 + max latency (ms) over core endpoints with gzip enabled."""
    routes = [
        ("landing", "/"),
        ("report_html", f"/s/{sample_slug}"),
        ("api_state", f"/api/state?job={sample_slug}&slim=1"),
        ("api_sessions", "/api/sessions"),
        ("api_domlinks", f"/api/domain-links?job={sample_slug}&d=site01.example"),
        ("api_replay", f"/api/replay-media?job={sample_slug}"),
        ("asset_thumb", "/asset?p=webscans/webscan_whale_gallery_imgs/site01-example.jpg&w=520"),
        ("media_thumb", "/media?u=https%3A%2F%2Fsite01.example%2Fmedia%2Fjanedoee-p0-1.jpg&w=360"),
    ]
    hdrs = {"Accept-Encoding": "gzip", "Accept": "image/webp,*/*"}
    by_route: dict[str, list[float]] = {name: [] for name, _ in routes}
    all_ms: list[float] = []
    errors = 0
    for _ in range(n_rounds):
        for name, path in routes:
            t0 = time.perf_counter()
            code, _body, _h = _http_get_bytes(base + path, headers=hdrs, timeout=15.0)
            dt = (time.perf_counter() - t0) * 1000.0
            if code != 200:
                errors += 1
            by_route[name].append(dt)
            all_ms.append(dt)
    per = {
        name: {"p50_ms": _pct(v, 50), "p95_ms": _pct(v, 95), "max_ms": round(max(v), 2) if v else 0.0}
        for name, v in by_route.items()
    }
    return {
        "overall_p95_ms": _pct(all_ms, 95),
        "overall_max_ms": round(max(all_ms), 2) if all_ms else 0.0,
        "sessions_p95_ms": per["api_sessions"]["p95_ms"],
        "sessions_max_ms": per["api_sessions"]["max_ms"],
        "state_p95_ms": per["api_state"]["p95_ms"],
        "report_html_p95_ms": per["report_html"]["p95_ms"],
        "errors": errors,
        "by_route": per,
    }


def _populate_history_reports(ultra_dir: pathlib.Path, asset_cache: pathlib.Path, n_hist: int = 108) -> list[str]:
    """Add n_hist finished scans on disk (so total >= 110 with demo + whale)."""
    slugs = []
    hosts = [f"site{i:02d}.example" for i in range(1, 31)]
    gal_src = asset_cache / "gal_00.jpg"
    if not gal_src.exists():
        gal_src.write_bytes(make_synthetic_jpeg(600, 450, seed=77, skin_tone=False))
    cse_src = asset_cache / "cse_v2_00.jpg"
    if not cse_src.exists():
        cse_src.write_bytes(make_synthetic_jpeg(180, 220, seed=88, skin_tone=False, detailed=False))
    b64_thumb = "data:image/jpeg;base64," + base64.b64encode(cse_src.read_bytes()).decode("ascii")

    for idx in range(1, n_hist + 1):
        slug = f"histRep{idx:05d}"
        handle = f"janedoeeh{idx:03d}"
        prefix = f"webscans/webscan_hist{idx:05d}"
        is_big = idx <= 15
        n_doms = 20 if is_big else 6
        per_dom = 40 if is_big else 12
        recs = []
        meta_lines = []
        dm_lines = []
        for hi in range(n_doms):
            dom = hosts[hi]
            pages = [f"https://{dom}/models/{handle}/{p}/" for p in range(1, (per_dom // 4) + 1)]
            media = [f"https://{dom}/media/{handle}-h{hi:02d}-m{m:03d}.jpg" for m in range(per_dom - len(pages))]
            recs.append({"domain": dom, "pages": pages, "media": media})
            for u in pages:
                meta_lines.append(json.dumps({"url": u, "domain": dom, "bucket": "LIKELY"}))
            for u in media:
                meta_lines.append(json.dumps({"url": u, "domain": dom, "bucket": "LIKELY"}))
                dm_lines.append(u)
        (ultra_dir / f"{prefix}.crawl.json").write_text(json.dumps(recs), encoding="utf-8")
        (ultra_dir / f"{prefix}.real_aliases.txt").write_text(handle + "\n", encoding="utf-8")
        (ultra_dir / f"{prefix}.mega.json").write_text("[]", encoding="utf-8")
        exdir = ultra_dir / "exports" / f"{prefix}_latest"
        exdir.mkdir(parents=True, exist_ok=True)
        (exdir / "metadata.jsonl").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")
        (exdir / "direct_media_urls.txt").write_text("\n".join(dm_lines) + "\n", encoding="utf-8")
        if is_big:
            cse = {
                "google_total": 1200,
                "sites": [{"domain": hosts[i], "url": f"https://{hosts[i]}/models/{handle}/", "occ": 20} for i in range(8)],
                "top_leaks": [f"https://{hosts[i]}/models/{handle}/1/" for i in range(4)],
                "img_meta": [{"data": b64_thumb, "host": hosts[i % 8], "title": f"{handle} #{i}"} for i in range(8)],
                "images": [b64_thumb] * 8,
            }
            (ultra_dir / f"{prefix}.cse.json").write_text(json.dumps(cse), encoding="utf-8")
        (ultra_dir / ".live_sessions" / f"{slug}.json").write_text(
            json.dumps({"slug": slug, "handle": handle, "aliases": [handle], "prefix": prefix,
                        "created": 1700000000 + idx}),
            encoding="utf-8",
        )
        slugs.append(slug)
    return slugs


def _report_fp(base: str, slug: str) -> dict:
    _, raw_st, _ = _http_get_bytes(f"{base}/api/state?job={slug}", timeout=15.0)
    st = json.loads(raw_st.decode("utf-8"))
    _, raw_lk, _ = _http_get_bytes(f"{base}/api/links?job={slug}", timeout=15.0)
    links = [ln for ln in raw_lk.decode("utf-8").splitlines() if ln.strip()]
    _, raw_as, _ = _http_get_bytes(f"{base}/api/assets?job={slug}", timeout=15.0)
    assets = json.loads(raw_as.decode("utf-8"))
    return output_fingerprint(st, links, assets=assets)


def _open_sse_and_read_first(port: int, path: str, headers_extra: str = "", hold_s: float = 0.0,
                             close_immediately: bool = True):
    """Connect raw TCP SSE client, read initial frame(s), optionally hold, then close or return socket."""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(
        (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept-Encoding: gzip\r\n"
         + headers_extra + "Connection: keep-alive\r\n\r\n").encode("latin1")
    )
    raw = b""
    hdr = None
    decomp = None
    sse_buf = ""
    frames = []
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        rdy, _, _ = select.select([s], [], [], 0.1)
        if not rdy:
            if frames:
                break
            continue
        c = s.recv(65536)
        if not c:
            break
        raw += c
        if hdr is None and b"\r\n\r\n" in raw:
            hdr, body = raw.split(b"\r\n\r\n", 1)
            if b"content-encoding: gzip" in hdr.lower():
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw = body
        if hdr is not None and raw:
            chunk = decomp.decompress(raw) if decomp else raw
            raw = b""
            sse_buf += chunk.decode("utf-8", "replace")
            while "\n\n" in sse_buf:
                fr, sse_buf = sse_buf.split("\n\n", 1)
                if not fr.strip() or fr.strip().startswith(":"):
                    continue
                ev = {"id": "", "event": "", "data": ""}
                for ln in fr.splitlines():
                    if ln.startswith("id:"):
                        ev["id"] = ln[3:].strip()
                    elif ln.startswith("event:"):
                        ev["event"] = ln[6:].strip()
                    elif ln.startswith("data:"):
                        ev["data"] += ln[5:].strip()
                frames.append(ev)
            if any(f["event"] in ("assets", "batch", "sync") for f in frames):
                break
    if hold_s > 0:
        time.sleep(hold_s)
    if close_immediately:
        try:
            s.close()
        except OSError:
            pass
        return frames, None
    return frames, s


def _wait_scan_done(base: str, slug: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        code, raw, _ = _http_get_bytes(f"{base}/api/state?job={slug}&slim=1", timeout=10.0)
        if code == 200:
            last = json.loads(raw.decode("utf-8"))
            sc = last.get("scan") or {}
            if not sc.get("running") and sc.get("phase") == "done":
                return last
        time.sleep(0.06)
    return last


def _wait_scan_phase(base: str, slug: str, target_phases: tuple[str, ...], timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        code, raw, _ = _http_get_bytes(f"{base}/api/state?job={slug}&slim=1", timeout=10.0)
        if code == 200:
            last = json.loads(raw.decode("utf-8"))
            sc = last.get("scan") or {}
            if sc.get("phase") in target_phases or (not sc.get("running") and sc.get("phase") == "done"):
                return last
        time.sleep(0.04)
    return last


# ---------------------------------------------------------------------------
# (a1) Real pipeline cancel / delete / scratch / rate audit
# ---------------------------------------------------------------------------
def run_real_pipeline_lifecycle(ultra_src: pathlib.Path, asset_cache: pathlib.Path, stub_srv) -> dict:
    tmp = tempfile.TemporaryDirectory(prefix="ultra-nh4-real-")
    root = pathlib.Path(tmp.name)
    ultra_dir = root / "ultra"
    shim_dir = root / "shim"
    bin_dir = root / "bin"
    pids_file = root / "pids.txt"
    probe_path = root / "probe.json"
    copy_ultra_tree(ultra_src, ultra_dir)
    write_stub_detection_map(ultra_dir, n_hosts=12)
    write_soak_sitecustomize(shim_dir, bin_dir=bin_dir)

    proc = err_fh = None
    try:
        proc, err_fh, _err_path, base = _start_ultra_server_common(
            ultra_dir,
            scan_enabled=True,
            shim_dir=shim_dir,
            bin_dir=bin_dir,
            extra_env={
                "ULTRA_BENCH_STUB_PORT": str(stub_srv.port),
                "ULTRA_PIDS_FILE": str(pids_file),
                "ULTRA_SOAK_PROBE_PATH": str(probe_path),
                "MAX_LIVE_SCANS": "4",
            },
            start_new_session=True,
        )
        port = urllib.parse.urlsplit(base).port
        tmp_dir = ultra_dir / ".bench_tmp"

        # Baseline probe before any scan
        base_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)

        # 1. Complete 1 real scan (check stub request count & peak/s + output fingerprint)
        req_idx0 = len(stub_srv.requests)
        t_scan0 = time.monotonic()
        c, res = _http_post_json(f"{base}/api/scan", {"handle": "janedoee", "aliases": [], "no_cse": True, "no_variations": True})
        assert c == 200 and res.get("ok"), f"real scan start failed: {c} {res}"
        slug_done = res["slug"]
        st_done = _wait_scan_done(base, slug_done, timeout=45.0)
        t_scan1 = time.monotonic()
        scan_reqs = stub_srv.snapshot_requests(t_scan1)[req_idx0:]
        # Peak req/s across 1-second sliding windows
        ts_sorted = sorted(r["t0"] for r in scan_reqs)
        peak_rps = 0
        j = 0
        for i, t in enumerate(ts_sorted):
            while ts_sorted[j] < t - 1.0:
                j += 1
            peak_rps = max(peak_rps, i - j + 1)
        fp_done = _report_fp(base, slug_done)
        after_1scan_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)

        # 2. Delete the completed scan -> verify all its files are gone (incl. root webscan_*-aliases.txt!)
        pfx_done = (st_done.get("prefix") or "")
        base_done = os.path.basename(pfx_done)
        _http_post_json(f"{base}/api/sessions/delete", {"slug": slug_done})
        time.sleep(0.3)
        deleted_done_leftovers = [
            str(p.relative_to(ultra_dir))
            for p in ultra_dir.rglob("*")
            if base_done and base_done in p.name
        ]

        # 3. Cancel at phase 1 (scan)
        c, r1 = _http_post_json(f"{base}/api/scan", {"handle": "janedoee", "aliases": [], "no_cse": True, "no_variations": True})
        slug_p1 = r1["slug"]
        _wait_scan_phase(base, slug_p1, ("scan", "cse", "crawl"), timeout=10.0)
        _http_post_json(f"{base}/api/scan/cancel?job={slug_p1}", {})
        _wait_scan_done(base, slug_p1, timeout=15.0)
        time.sleep(0.4)
        p1_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)

        # 4. Cancel at phase 2 (crawl) + cancel a QUEUED scan behind it!
        c, r2 = _http_post_json(f"{base}/api/scan", {"handle": "janedoee", "aliases": [], "no_cse": True, "no_variations": True})
        slug_p2 = r2["slug"]
        c, rq = _http_post_json(f"{base}/api/scan", {"handle": "janedoee", "aliases": [], "no_cse": True, "no_variations": True})
        slug_q = rq["slug"]
        _wait_scan_phase(base, slug_q, ("queued",), timeout=10.0)
        t_qcancel0 = time.monotonic()
        _http_post_json(f"{base}/api/scan/cancel?job={slug_q}", {})
        # Does the queued scan stop promptly BEFORE slug_p2 finishes?
        _wait_scan_done(base, slug_q, timeout=3.0)
        q_cancel_ms = round((time.monotonic() - t_qcancel0) * 1000.0, 1)
        st_q_after = json.loads(_http_get_bytes(f"{base}/api/state?job={slug_q}&slim=1")[1].decode())
        q_stopped_promptly = not (st_q_after.get("scan") or {}).get("running", True)

        _wait_scan_phase(base, slug_p2, ("crawl",), timeout=15.0)
        _http_post_json(f"{base}/api/scan/cancel?job={slug_p2}", {})
        _wait_scan_done(base, slug_p2, timeout=15.0)
        # Ensure queued scan also finished if it had stayed stuck
        _wait_scan_done(base, slug_q, timeout=10.0)
        time.sleep(0.4)
        p2_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)

        # 5. Delete a running scan while an SSE viewer is connected
        c, r3 = _http_post_json(f"{base}/api/scan", {"handle": "janedoee", "aliases": [], "no_cse": True, "no_variations": True})
        slug_del = r3["slug"]
        st_del0 = _wait_scan_phase(base, slug_del, ("scan", "cse", "crawl"), timeout=10.0)
        pfx_del = st_del0.get("prefix") or ""
        base_del = os.path.basename(pfx_del)
        _, sse_sock = _open_sse_and_read_first(port, f"/api/stream?job={slug_del}", close_immediately=False)
        t_del0 = time.monotonic()
        _http_post_json(f"{base}/api/sessions/delete", {"slug": slug_del})
        # Check if SSE stream closes cleanly on its own (without client closing first) within 2.5s
        sse_closed_on_delete = False
        if sse_sock is not None:
            sse_sock.settimeout(0.2)
            dl = time.monotonic() + 2.5
            while time.monotonic() < dl:
                try:
                    data = sse_sock.recv(4096)
                    if not data:
                        sse_closed_on_delete = True
                        break
                except socket.timeout:
                    continue
                except OSError:
                    sse_closed_on_delete = True
                    break
            try:
                sse_sock.close()
            except OSError:
                pass
        del_wait_ms = round((time.monotonic() - t_del0) * 1000.0, 1)
        time.sleep(0.5)
        deleted_run_leftovers = [
            str(p.relative_to(ultra_dir))
            for p in ultra_dir.rglob("*")
            if base_del and base_del in p.name
        ]
        after_del_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)

        # 6. Verify next scan starts normally and finishes rc=0
        c, rn = _http_post_json(f"{base}/api/scan", {"handle": "janedoee", "aliases": [], "no_cse": True, "no_variations": True})
        next_ok = False
        next_rc = None
        if c == 200 and rn.get("ok"):
            stn = _wait_scan_done(base, rn["slug"], timeout=45.0)
            next_rc = (stn.get("scan") or {}).get("rc")
            next_ok = (next_rc == 0)

        time.sleep(0.4)
        final_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)

        return {
            "base_probe": base_probe,
            "full_scan_s": round(t_scan1 - t_scan0, 2),
            "full_scan_total": fp_done["total"],
            "full_scan_rc": fp_done["scan_rc"],
            "stub_reqs_total": len(scan_reqs),
            "stub_reqs_peak_per_s": peak_rps,
            "after_1scan_root_alias_leaks": after_1scan_probe["root_alias_leaks"],
            "deleted_done_leftovers": deleted_done_leftovers,
            "p1_cancel_child_procs": p1_probe["child_procs"],
            "p1_cancel_tmp_dir_entries": p1_probe["tmp_dir_entries"],
            "queued_cancel_stopped_promptly": q_stopped_promptly,
            "queued_cancel_ms": q_cancel_ms,
            "p2_cancel_child_procs": p2_probe["child_procs"],
            "p2_cancel_tmp_dir_entries": p2_probe["tmp_dir_entries"],
            "sse_closed_on_delete": sse_closed_on_delete,
            "del_wait_ms": del_wait_ms,
            "deleted_run_leftovers": deleted_run_leftovers,
            "after_del_child_procs": after_del_probe["child_procs"],
            "after_del_tmp_dir_entries": after_del_probe["tmp_dir_entries"],
            "next_scan_ok": next_ok,
            "next_scan_rc": next_rc,
            "final_child_procs": final_probe["child_procs"],
            "final_root_alias_leaks": final_probe["root_alias_leaks"],
            "final_tmp_file_leaks": final_probe["tmp_file_leaks"],
            "final_tmp_dir_entries": final_probe["tmp_dir_entries"],
            "final_threads_os": final_probe["threads_os"],
            "final_open_fds": final_probe["open_fds"],
            "fingerprint": fp_done,
        }
    finally:
        stop_proc(proc, err_fh, pids_file=pids_file)
        tmp.cleanup()


# ---------------------------------------------------------------------------
# (a2) Server soak: 100 scans + 1,000 report opens + 110+ on disk + viewer churn
# ---------------------------------------------------------------------------
def run_server_soak(
    ultra_src: pathlib.Path,
    asset_cache: pathlib.Path,
    stub_port: int,
    n_scans: int = 100,
    n_opens: int = 1000,
    n_viewers: int = 100,
    n_hist: int = 108,
) -> dict:
    tmp = tempfile.TemporaryDirectory(prefix="ultra-nh4-srv-")
    root = pathlib.Path(tmp.name)
    ultra_dir = root / "ultra"
    shim_dir = root / "shim"
    bin_dir = root / "bin"
    pids_file = root / "pids.txt"
    probe_path = root / "probe.json"
    copy_ultra_tree(ultra_src, ultra_dir)
    populate_demo_and_whale(ultra_dir, asset_cache)
    hist_slugs = _populate_history_reports(ultra_dir, asset_cache, n_hist=n_hist)
    write_stub_detection_map(ultra_dir, n_hosts=12)
    (ultra_dir / "pipeline_steps.py").write_text(SYNTH_PIPELINE_SRC, encoding="utf-8")
    write_soak_sitecustomize(shim_dir, bin_dir=bin_dir)

    burst_cfg = {
        "n_hosts": 12,
        "init_links": 48,
        "burst_steps": 2,
        "leaks_per_step": 12,
        "step_interval": 0.02,
        "unchanged_pause": 0.0,
        "n_cse_thumbs": 4,
        "n_gallery": 4,
        "hold_before_exit": 0.0,
        "asset_cache": str(asset_cache),
    }
    cfg_path = root / "burst_cfg.json"
    cfg_path.write_text(json.dumps(burst_cfg), encoding="utf-8")

    proc = err_fh = None
    try:
        proc, err_fh, _err_path, base = _start_ultra_server_common(
            ultra_dir,
            scan_enabled=True,
            shim_dir=shim_dir,
            bin_dir=bin_dir,
            extra_env={
                "ULTRA_BENCH_STUB_PORT": str(stub_port),
                "ULTRA_RT_BURST_CFG": str(cfg_path),
                "ULTRA_PIDS_FILE": str(pids_file),
                "ULTRA_SOAK_PROBE_PATH": str(probe_path),
                "MAX_LIVE_SCANS": "4",
            },
            start_new_session=True,
        )
        port = urllib.parse.urlsplit(base).port
        tmp_dir = ultra_dir / ".bench_tmp"
        all_disk_slugs = ["demoReport01", "whaleRep0001"] + hist_slugs

        # Record baseline fingerprints for finished reports we MUST preserve identically
        check_slugs = ["demoReport01", "whaleRep0001", hist_slugs[0], hist_slugs[10], hist_slugs[-1]]
        fp_before = {sl: _report_fp(base, sl) for sl in check_slugs}

        # Grab an initial Last-Event-ID on whaleRep0001 so we can test reconnect after soak/eviction
        whale_frames0, _ = _open_sse_and_read_first(port, "/api/stream?job=whaleRep0001", close_immediately=True)
        whale_leid0 = next((f["id"] for f in reversed(whale_frames0) if f.get("id")), "")

        # --- WARM PHASE: 5 scans + 50 opens + 10 viewer joins/drops ---
        warm_scans = min(5, n_scans)
        warm_opens = min(50, n_opens)
        warm_viewers = min(10, n_viewers)
        created_slugs: list[str] = []

        def _do_open(slug: str, idx: int):
            hdrs = {"Accept-Encoding": "gzip", "Accept": "image/webp,*/*"}
            if idx % 3 == 0:
                _http_get_bytes(f"{base}/s/{slug}", headers=hdrs)
            _http_get_bytes(f"{base}/api/state?job={slug}&slim=1", headers=hdrs)
            if idx % 4 == 0:
                _http_get_bytes(f"{base}/api/domain-links?job={slug}&d=site01.example", headers=hdrs)
            if idx % 5 == 0:
                _http_get_bytes(f"{base}/api/replay-media?job={slug}", headers=hdrs)
            if idx % 8 == 0:
                gi = (idx // 8) % 40
                dom_fn = f"site{gi + 1:02d}-example.jpg"
                _http_get_bytes(f"{base}/asset?p=webscans/webscan_whale_gallery_imgs/{dom_fn}&w=520", headers=hdrs)
            if idx % 6 == 0:
                mu = urllib.parse.quote(f"https://site{(idx % 12) + 1:02d}.example/media/janedoee-soak-{idx}.jpg", safe="")
                _http_get_bytes(f"{base}/media?u={mu}&w=360", headers=hdrs)
            if idx % 10 == 0:
                _http_get_bytes(f"{base}/api/sessions", headers=hdrs)

        for i in range(warm_scans):
            c, r = _http_post_json(f"{base}/api/scan", {"handle": f"janedoeew{i}", "aliases": [], "no_variations": True})
            if c == 200 and r.get("ok"):
                created_slugs.append(r["slug"])
                _wait_scan_done(base, r["slug"], timeout=15.0)
        for i in range(warm_opens):
            _do_open(all_disk_slugs[i % len(all_disk_slugs)], i)
        for i in range(warm_viewers):
            sl = all_disk_slugs[i % len(all_disk_slugs)]
            _open_sse_and_read_first(port, f"/api/stream?job={sl}", close_immediately=True)

        # Wait briefly for warm phase to settle, then take WARM snapshot + latency
        time.sleep(2.5)
        warm_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)
        warm_lat = _measure_latency_battery(base, "whaleRep0001", n_rounds=10)

        # --- MAIN SOAK: remaining scans, opens, viewer joins/drops, cancels, deletes ---
        t_soak0 = time.monotonic()
        rem_scans = n_scans - warm_scans
        rem_opens = n_opens - warm_opens
        rem_viewers = n_viewers - warm_viewers
        scans_completed = warm_scans
        scans_cancelled = 0
        scans_deleted = 0
        deleted_slugs: list[tuple[str, str]] = []

        # Interleave scans, opens (in small concurrent bursts), and SSE viewer join/drops
        opens_done = 0
        viewers_done = 0
        opens_per_scan = max(1, rem_opens // max(1, rem_scans))
        viewers_per_scan = max(1, rem_viewers // max(1, rem_scans)) if rem_viewers else 0

        for si in range(rem_scans):
            mode = "cancel" if (si % 10 == 4) else ("delete" if (si % 10 == 9) else "complete")
            c, r = _http_post_json(
                f"{base}/api/scan",
                {"handle": f"janedoees{si:03d}", "aliases": [], "no_cse": (si % 4 != 0), "no_variations": True},
            )
            slug = r.get("slug") if (c == 200 and r.get("ok")) else ""
            if slug:
                if mode == "cancel":
                    time.sleep(0.06)
                    _http_post_json(f"{base}/api/scan/cancel?job={slug}", {})
                    _wait_scan_done(base, slug, timeout=15.0)
                    scans_cancelled += 1
                    created_slugs.append(slug)
                elif mode == "delete":
                    st_d = _wait_scan_done(base, slug, timeout=15.0)
                    pfx = st_d.get("prefix") or ""
                    _http_post_json(f"{base}/api/sessions/delete", {"slug": slug})
                    scans_deleted += 1
                    if pfx:
                        deleted_slugs.append((slug, os.path.basename(pfx)))
                else:
                    _wait_scan_done(base, slug, timeout=15.0)
                    scans_completed += 1
                    created_slugs.append(slug)

            # Report opens batch (across all 110+ on-disk scans + newly created scans)
            pool = all_disk_slugs + created_slugs[-20:]
            batch_n = min(opens_per_scan, rem_opens - opens_done)
            if batch_n > 0:
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    futs = [
                        ex.submit(_do_open, pool[(opens_done + k) % len(pool)], opens_done + k)
                        for k in range(batch_n)
                    ]
                    for f in futs:
                        f.result()
                opens_done += batch_n

            # SSE viewer join & drop batch
            v_n = min(viewers_per_scan, rem_viewers - viewers_done)
            for k in range(v_n):
                sl = pool[(viewers_done + k) % len(pool)]
                _open_sse_and_read_first(port, f"/api/stream?job={sl}", close_immediately=True)
            viewers_done += v_n

        # Finish any leftover opens/viewers
        pool = all_disk_slugs + created_slugs[-20:]
        while opens_done < rem_opens:
            _do_open(pool[opens_done % len(pool)], opens_done)
            opens_done += 1
        while viewers_done < rem_viewers:
            _open_sse_and_read_first(port, f"/api/stream?job={pool[viewers_done % len(pool)]}", close_immediately=True)
            viewers_done += 1

        soak_s = round(time.monotonic() - t_soak0, 2)

        # Wait for dropped SSE viewers / producers to settle (3.5s)
        time.sleep(3.5)
        post_probe = _probe_server(proc, probe_path, ultra_dir, tmp_dir)
        post_lat = _measure_latency_battery(base, "whaleRep0001", n_rounds=10)

        # Parity check: all checked pre-existing finished reports still return identical output!
        parity_diffs = {}
        for sl in check_slugs:
            fp_after = _report_fp(base, sl)
            diffs = diff_outputs(fp_before[sl], fp_after)
            if diffs:
                parity_diffs[sl] = diffs

        # Old Last-Event-ID reconnect after eviction/soak must return valid frames (snapshot+assets or batch)
        leid_frames, _ = _open_sse_and_read_first(
            port, "/api/stream?job=whaleRep0001",
            headers_extra=f"Last-Event-ID: {whale_leid0}\r\n" if whale_leid0 else "",
            close_immediately=True,
        )
        leid_ok = any(f["event"] in ("snapshot", "assets", "batch") for f in leid_frames)

        # Check no deleted slug files remain on disk
        del_leftovers = []
        for sl, base_pfx in deleted_slugs:
            if (ultra_dir / ".live_sessions" / f"{sl}.json").exists():
                del_leftovers.append(f".live_sessions/{sl}.json")
            for p in ultra_dir.rglob("*"):
                if base_pfx and base_pfx in p.name:
                    del_leftovers.append(str(p.relative_to(ultra_dir)))

        def _ratio(post_v, warm_v):
            if not warm_v:
                return round(float(post_v), 2) if post_v else 1.0
            return round(post_v / warm_v, 2)

        ratios = {
            "rss_ratio": _ratio(post_probe["rss_mb"], warm_probe["rss_mb"]),
            "threads_os_ratio": _ratio(post_probe["threads_os"], warm_probe["threads_os"]),
            "open_fds_ratio": _ratio(post_probe["open_fds"], warm_probe["open_fds"]),
            "sessions_in_mem_ratio": _ratio(post_probe["sessions_in_mem"], warm_probe["sessions_in_mem"]),
            "events_in_mem_ratio": _ratio(post_probe["events_in_mem"], warm_probe["events_in_mem"]),
            "p95_ratio": _ratio(post_lat["overall_p95_ms"], warm_lat["overall_p95_ms"]),
            "max_ratio": _ratio(post_lat["overall_max_ms"], warm_lat["overall_max_ms"]),
            "sessions_p95_ratio": _ratio(post_lat["sessions_p95_ms"], warm_lat["sessions_p95_ms"]),
        }

        return {
            "soak_s": soak_s,
            "counts": {
                "scans_total": scans_completed + scans_cancelled + scans_deleted,
                "scans_completed": scans_completed,
                "scans_cancelled": scans_cancelled,
                "scans_deleted": scans_deleted,
                "report_opens": warm_opens + opens_done,
                "viewers_churned": warm_viewers + viewers_done,
                "preexisting_reports": len(all_disk_slugs),
            },
            "warm": warm_probe,
            "post": post_probe,
            "warm_lat": warm_lat,
            "post_lat": post_lat,
            "ratios": ratios,
            "parity_diffs": parity_diffs,
            "leid_reconnect_ok": leid_ok,
            "deleted_leftovers": del_leftovers[:20],
            "deleted_leftovers_count": len(del_leftovers),
        }
    finally:
        stop_proc(proc, err_fh, pids_file=pids_file)
        tmp.cleanup()


# ---------------------------------------------------------------------------
# (b) Page soak: 2h simulated scan events + 20 consecutive scans without reload
# ---------------------------------------------------------------------------
PAGE_SOAK_INIT_JS = r"""
(() => {
  const S = window.__NH4 = {
    timeouts: new Set(),
    intervals: new Set(),
    rafs: new Set(),
    blobs: new Set(),
    esList: [],
    esListeners: new WeakMap(),
    fastForward: false,
    simNowOffset: 0,
  };

  const nST = window.setTimeout.bind(window);
  const nCT = window.clearTimeout.bind(window);
  const nSI = window.setInterval.bind(window);
  const nCI = window.clearInterval.bind(window);
  const nRAF = window.requestAnimationFrame.bind(window);
  const nCAF = window.cancelAnimationFrame.bind(window);

  window.setTimeout = function(fn, delay, ...args) {
    const effDelay = S.fastForward ? Math.min(Number(delay) || 0, 2) : delay;
    let id;
    const wrapped = function() {
      S.timeouts.delete(id);
      if (typeof fn === 'function') return fn.apply(this, args);
    };
    id = nST(wrapped, effDelay);
    S.timeouts.add(id);
    return id;
  };
  window.clearTimeout = function(id) {
    S.timeouts.delete(id);
    return nCT(id);
  };
  window.setInterval = function(fn, delay, ...args) {
    const id = nSI(fn, delay, ...args);
    S.intervals.add(id);
    return id;
  };
  window.clearInterval = function(id) {
    S.intervals.delete(id);
    return nCI(id);
  };
  window.requestAnimationFrame = function(cb) {
    let id;
    id = nRAF(ts => {
      S.rafs.delete(id);
      return cb(ts + S.simNowOffset);
    });
    S.rafs.add(id);
    return id;
  };
  window.cancelAnimationFrame = function(id) {
    S.rafs.delete(id);
    return nCAF(id);
  };

  if (window.URL && typeof URL.createObjectURL === 'function') {
    const origCreate = URL.createObjectURL.bind(URL);
    const origRevoke = URL.revokeObjectURL.bind(URL);
    URL.createObjectURL = function(obj) {
      const u = origCreate(obj);
      S.blobs.add(u);
      return u;
    };
    URL.revokeObjectURL = function(u) {
      S.blobs.delete(u);
      return origRevoke(u);
    };
  }

  const OrigES = window.EventSource;
  if (OrigES) {
    window.EventSource = function(url, cfg) {
      const inst = new OrigES(url, cfg);
      const map = {};
      S.esListeners.set(inst, map);
      const entry = { url: String(url), inst, listeners: map, closed: false };
      S.esList.push(entry);
      const origAdd = inst.addEventListener.bind(inst);
      inst.addEventListener = function(type, fn, opts) {
        (map[type] = map[type] || []).push(fn);
        return origAdd(type, fn, opts);
      };
      const origClose = inst.close.bind(inst);
      inst.close = function() {
        entry.closed = true;
        const ix = S.esList.indexOf(entry);
        if (ix >= 0) S.esList.splice(ix, 1);
        return origClose();
      };
      return inst;
    };
    window.EventSource.prototype = OrigES.prototype;
  }

  S.dispatchSSE = function(urlSubstr, type, payloadObj) {
    const data = typeof payloadObj === 'string' ? payloadObj : JSON.stringify(payloadObj);
    for (let i = S.esList.length - 1; i >= 0; i--) {
      const e = S.esList[i];
      if (!e.closed && e.url.indexOf(urlSubstr) >= 0) {
        const fns = e.listeners[type] || [];
        for (const fn of fns) fn({ type, data });
        return fns.length;
      }
    }
    return 0;
  };

  S.domStats = function() {
    const log = document.getElementById('scanlog');
    const logTxt = log ? (log.textContent || '') : '';
    const cancelBtn = document.getElementById('scancancel');
    return {
      dom_elements: document.querySelectorAll('*').length,
      active_timeouts: S.timeouts.size,
      active_intervals: S.intervals.size,
      active_rafs: S.rafs.size,
      active_timers: S.timeouts.size + S.intervals.size + S.rafs.size,
      active_blobs: S.blobs.size,
      open_es: S.esList.filter(e => !e.closed).length,
      scanlog_chars: logTxt.length,
      scanlog_lines: logTxt ? logTxt.split('\n').length : 0,
      wall_tiles: document.querySelectorAll('#livewall .wtile').length,
      shot_tiles: document.querySelectorAll('#shotgrid .shot').length,
      ss_panels: document.querySelectorAll('#siteshotgrids .gspanel').length,
      gstrip_panels: document.querySelectorAll('#gstrip .gspanel').length,
      toplist_rows: document.querySelectorAll('#toplist li').length,
      feed_rows: document.querySelectorAll('#feed .row').length,
      groups_count: document.querySelectorAll('#groups details.lg').length,
      bars_count: document.querySelectorAll('#bars .bar').length,
      cancel_btn_text: cancelBtn ? (cancelBtn.textContent || '').trim() : '',
    };
  };
})();
"""


def _page_metrics(page, cdp) -> dict:
    try:
        cdp.send("HeapProfiler.enable")
        cdp.send("HeapProfiler.collectGarbage")
        time.sleep(0.05)
        cdp.send("HeapProfiler.collectGarbage")
    except Exception:
        pass
    cdp.send("Performance.enable")
    m_raw = {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics").get("metrics", [])}
    dom = page.evaluate("() => window.__NH4.domStats()")
    return {
        "js_heap_mb": round(m_raw.get("JSHeapUsedSize", 0.0) / (1024 * 1024), 3),
        "cdp_nodes": int(m_raw.get("Nodes", 0)),
        "cdp_listeners": int(m_raw.get("JSEventListeners", 0)),
        **dom,
    }


def run_page_soak(
    ultra_src: pathlib.Path,
    asset_cache: pathlib.Path,
    stub_port: int,
    sim_minutes: int = 120,
    n_consec_scans: int = 20,
    shot_dir: pathlib.Path | None = None,
) -> dict:
    from playwright.sync_api import sync_playwright

    tmp = tempfile.TemporaryDirectory(prefix="ultra-nh4-page-")
    root = pathlib.Path(tmp.name)
    ultra_dir = root / "ultra"
    shim_dir = root / "shim"
    bin_dir = root / "bin"
    pids_file = root / "pids.txt"
    copy_ultra_tree(ultra_src, ultra_dir)
    write_stub_detection_map(ultra_dir, n_hosts=20)
    (ultra_dir / "pipeline_steps.py").write_text(SYNTH_PIPELINE_SRC, encoding="utf-8")
    write_soak_sitecustomize(shim_dir, bin_dir=bin_dir)

    # Burst config for 20 consecutive scans (fast, realistic gallery + CSE + 20 domains)
    burst_cfg = {
        "n_hosts": 20,
        "init_links": 100,
        "burst_steps": 2,
        "leaks_per_step": 15,
        "step_interval": 0.04,
        "unchanged_pause": 0.0,
        "n_cse_thumbs": 6,
        "n_gallery": 6,
        "hold_before_exit": 0.0,
        "asset_cache": str(asset_cache),
    }
    cfg_path = root / "burst_cfg.json"
    cfg_path.write_text(json.dumps(burst_cfg), encoding="utf-8")

    # Separate hold config for 2-hour simulated scan (stays running while we stream 2h of events)
    hold_cfg = dict(burst_cfg, hold_before_exit=25.0)
    hold_cfg_path = root / "hold_cfg.json"
    hold_cfg_path.write_text(json.dumps(hold_cfg), encoding="utf-8")

    non_loopback: list[str] = []

    def _guard_req(req):
        u = urllib.parse.urlsplit(req.url)
        if u.scheme in ("http", "https") and (u.hostname or "").lower() != "127.0.0.1":
            non_loopback.append(req.url)

    def _ratio(post_v, warm_v):
        if not warm_v:
            return round(float(post_v), 2) if post_v else 1.0
        return round(post_v / warm_v, 2)

    with sync_playwright() as pw:
        browser = _launch_browser(pw)
        try:
            # ---------------------------------------------------------------
            # (b1) 2 hours of simulated scan events on a live /s/<slug> page
            # ---------------------------------------------------------------
            proc1 = err1 = ctx1 = None
            try:
                proc1, err1, _, base1 = _start_ultra_server_common(
                    ultra_dir, scan_enabled=True, shim_dir=shim_dir, bin_dir=bin_dir,
                    extra_env={
                        "ULTRA_BENCH_STUB_PORT": str(stub_port),
                        "ULTRA_RT_BURST_CFG": str(hold_cfg_path),
                        "ULTRA_PIDS_FILE": str(pids_file),
                        "MAX_LIVE_SCANS": "4",
                    },
                    start_new_session=True,
                )
                c, r = _http_post_json(f"{base1}/api/scan", {"handle": "janedoeesim", "aliases": [], "no_variations": True})
                assert c == 200 and r.get("ok"), f"2h scan start failed: {c} {r}"
                sim_slug = r["slug"]

                ctx1 = browser.new_context(viewport={"width": 1280, "height": 800})
                ctx1.add_init_script(PAGE_SOAK_INIT_JS)
                page1 = ctx1.new_page()
                page1.on("request", _guard_req)
                cdp1 = ctx1.new_cdp_session(page1)
                page1.goto(f"{base1}/s/{sim_slug}", wait_until="domcontentloaded", timeout=30000)
                page1.wait_for_function(
                    "() => window.__NH4.esList.some(e => !e.closed && e.url.includes('/api/stream'))"
                    " && window.__NH4.esList.some(e => !e.closed && e.url.includes('/api/scan/stream'))"
                    " && document.querySelectorAll('#groups details.lg').length >= 10",
                    timeout=20000,
                )
                # Expand first domain group to verify open groups stay healthy across 2h
                page1.locator('#groups details[data-dom="site01.example"] summary').first.click()
                page1.wait_for_timeout(150)

                def _inject_minutes(start_min: int, end_min: int):
                    page1.evaluate(
                        """async ({startMin, endMin}) => {
                          const S = window.__NH4;
                          S.fastForward = true;
                          const nDoms = 30;
                          const doms = [];
                          for (let i = 1; i <= nDoms; i++) doms.push('site' + String(i).padStart(2, '0') + '.example');
                          const counts = new Array(nDoms).fill(20);
                          for (let m = startMin; m < endMin; m++) {
                            S.simNowOffset = m * 60000;
                            const evs = [];
                            const logLines = [];
                            for (let k = 0; k < 25; k++) {
                              const di = (m * 7 + k) % nDoms;
                              counts[di]++;
                              const dom = doms[di];
                              const url = `https://${dom}/media/janedoeesim-m${m}-k${k}.jpg`;
                              evs.push({ seq: 10000 + m * 25 + k, t: m * 60 + k * 2, domain: dom, url, kind: 'image', bucket: 'LIKELY' });
                            }
                            for (let l = 0; l < 30; l++) {
                              logLines.push(`[crawl] [${(m % 30) + 1} / 30] minute ${m + 1} line ${l + 1} found media on ${doms[l % nDoms]}`);
                            }
                            const tot = counts.reduce((a, b) => a + b, 0);
                            const repDoms = doms.map((d, i) => ({ domain: d, n: counts[i], likely: counts[i], s: (m * 31 + i) & 0xffff }))
                              .sort((a, b) => b.n - a.n);
                            const byDom = {};
                            for (let i = 0; i < 10; i++) {
                              const d = repDoms[i].domain;
                              byDom[d] = [
                                { url: `https://${d}/models/janedoeesim/1/`, kind: 'page', bucket: 'LIKELY' },
                                { url: `https://${d}/media/janedoeesim-m${m}-k0.jpg`, kind: 'image', bucket: 'LIKELY' },
                              ];
                            }
                            const state = {
                              seq: 10000 + (m + 1) * 20, total: tot, pages: nDoms * 5, mode: 'report',
                              source: 'live crawl', status: `scanning @janedoeesim · ${tot} links`, done: false,
                              asset_counts: { gallery: 6, cse: 0, grids: 0, linkcards: 0, gimages: 6 },
                              report: {
                                likely: tot, possible: 0, total: tot, pages: nDoms * 5, direct_media: tot - nDoms * 5,
                                domains: repDoms, aliases: ['janedoeesim'], phase: 'scanning',
                                cse_sites: repDoms.slice(0, 12).map(x => ({ domain: x.domain, url: 'https://' + x.domain + '/janedoeesim/', occ: x.n })),
                                top_leaks: repDoms.slice(0, 8).map(x => 'https://' + x.domain + '/models/janedoeesim/1/'),
                                google_total: 42800, handle: 'janedoeesim', n_hosting: nDoms, n_sites: nDoms, quote: 500, monthly: 250, mega: [],
                              },
                              by_domain: byDom,
                              scan: { running: true, status: 'phase 2/2 · deep crawl', handle: 'janedoeesim', prefix: '', seq: (m + 1) * 30, rc: null, phase: 'crawl', step_idx: 3, prog: [(m % 30) + 1, 30] },
                            };
                            S.dispatchSSE('/api/stream', 'batch', { events: evs, state });
                            S.dispatchSSE('/api/scan/stream', 'lines', { lines: logLines, scan: state.scan });
                            if (m % 4 === 3) {
                              await new Promise(r => requestAnimationFrame(() => setTimeout(r, 15)));
                            }
                          }
                          // Let wall pump & rAF drain
                          for (let w = 0; w < 20; w++) {
                            await new Promise(r => requestAnimationFrame(() => setTimeout(r, 25)));
                          }
                          S.fastForward = false;
                        }""",
                        {"startMin": start_min, "endMin": end_min},
                    )

                # Warm = first 24 simulated minutes + wait for site panels to reach steady state (cap = 18 host panels),
                # then run a full `sim_minutes` (120 min = 2 hours) AFTER warm for true steady-state leak measurement.
                warm_mins = 24
                _inject_minutes(0, warm_mins)
                page1.evaluate("() => { window.__NH4.fastForward = true; }")
                try:
                    page1.wait_for_function(
                        "() => document.querySelectorAll('#siteshotgrids .gspanel:not(.cseshot)').length >= 18",
                        timeout=15000,
                    )
                except Exception:
                    pass
                page1.evaluate("() => { window.__NH4.fastForward = false; }")
                page1.wait_for_timeout(400)
                p2h_warm = _page_metrics(page1, cdp1)

                _inject_minutes(warm_mins, warm_mins + sim_minutes)
                page1.wait_for_timeout(600)
                p2h_post = _page_metrics(page1, cdp1)

                if shot_dir is not None:
                    shot_dir.mkdir(parents=True, exist_ok=True)
                    page1.screenshot(path=str(shot_dir / "page-2h-desktop.png"))

                # Cancel the hold scan cleanly
                _http_post_json(f"{base1}/api/scan/cancel?job={sim_slug}", {})
                page_2h = {
                    "sim_minutes": sim_minutes,
                    "warm_minutes": warm_mins,
                    "warm": p2h_warm,
                    "post": p2h_post,
                    "ratios": {
                        "js_heap_ratio": _ratio(p2h_post["js_heap_mb"], p2h_warm["js_heap_mb"]),
                        "cdp_nodes_ratio": _ratio(p2h_post["cdp_nodes"], p2h_warm["cdp_nodes"]),
                        "dom_elements_ratio": _ratio(p2h_post["dom_elements"], p2h_warm["dom_elements"]),
                        "cdp_listeners_ratio": _ratio(p2h_post["cdp_listeners"], p2h_warm["cdp_listeners"]),
                        "active_timers_ratio": _ratio(p2h_post["active_timers"], p2h_warm["active_timers"]),
                        "scanlog_lines_ratio": _ratio(p2h_post["scanlog_lines"], p2h_warm["scanlog_lines"]),
                    },
                }
            finally:
                if ctx1 is not None:
                    ctx1.close()
                stop_proc(proc1, err1, pids_file=pids_file)

            # ---------------------------------------------------------------
            # (b2) 20 scans started in a row without reload (real UI clicks)
            # ---------------------------------------------------------------
            proc2 = err2 = ctx2 = None
            try:
                proc2, err2, _, base2 = _start_ultra_server_common(
                    ultra_dir, scan_enabled=True, shim_dir=shim_dir, bin_dir=bin_dir,
                    extra_env={
                        "ULTRA_BENCH_STUB_PORT": str(stub_port),
                        "ULTRA_RT_BURST_CFG": str(cfg_path),
                        "ULTRA_PIDS_FILE": str(pids_file),
                        "MAX_LIVE_SCANS": "4",
                    },
                    start_new_session=True,
                )
                ctx2 = browser.new_context(viewport={"width": 1280, "height": 800})
                ctx2.add_init_script(PAGE_SOAK_INIT_JS)
                page2 = ctx2.new_page()
                page2.on("request", _guard_req)
                cdp2 = ctx2.new_cdp_session(page2)
                page2.goto(f"{base2}/", wait_until="domcontentloaded", timeout=30000)
                page2.wait_for_selector("#scanhandle", state="visible", timeout=15000)

                p20_warm = None
                cancel_btn_on_scan2 = ""
                for si in range(1, n_consec_scans + 1):
                    if si > 1:
                        # Wait for phase-done (so .ctabar / #newscanbtn is visible), close card popup if open
                        page2.wait_for_function("() => document.body.classList.contains('phase-done')", timeout=15000)
                        page2.evaluate("""() => {
                          const cp = document.getElementById('cardpop');
                          if (cp) cp.classList.remove('show');
                        }""")
                        page2.locator("#newscanbtn").click(force=True)
                        page2.wait_for_selector("#scanhandle", state="visible", timeout=10000)

                    prev_path = page2.evaluate("() => location.pathname")
                    page2.evaluate("""() => {
                      const cp = document.getElementById('cardpop');
                      if (cp) cp.classList.remove('show');
                    }""")
                    page2.fill("#scanhandle", f"janedoee{si:02d}", force=True)
                    page2.locator("#scango").click(force=True)
                    # Wait until NEW scan slug is pushed to URL
                    page2.wait_for_function(
                        "(prev) => location.pathname.startsWith('/s/') && location.pathname !== prev",
                        arg=prev_path,
                        timeout=15000,
                    )
                    if si == 2:
                        cancel_btn_on_scan2 = page2.evaluate(
                            "() => (document.getElementById('scancancel') && document.getElementById('scancancel').textContent || '').trim()"
                        )
                    # Wait for scan to complete (scandone + phase-done + groups populated)
                    page2.wait_for_function(
                        "() => document.body.classList.contains('scandone') && document.body.classList.contains('phase-done') && document.querySelectorAll('#groups details.lg').length >= 10",
                        timeout=25000,
                    )
                    # Dismiss card popup if it opened, then open one domain group to test lazy group DOM & retry cleanup
                    page2.evaluate("""() => {
                      const cp = document.getElementById('cardpop');
                      if (cp) cp.classList.remove('show');
                    }""")
                    first_sum = page2.locator("#groups details.lg summary").first
                    if first_sum.count() > 0:
                        first_sum.click(force=True)
                    if si % 2 == 0:
                        page2.locator("#cardbtn").click(force=True)
                        page2.wait_for_timeout(200)
                    if si in (2, n_consec_scans):
                        # Wait past the 4s download-blob revoke timer so only truly leaked blobs remain
                        page2.wait_for_timeout(4500)
                        if si == 2:
                            p20_warm = _page_metrics(page2, cdp2)
                    else:
                        page2.wait_for_timeout(100)

                p20_post = _page_metrics(page2, cdp2)
                if shot_dir is not None:
                    shot_dir.mkdir(parents=True, exist_ok=True)
                    page2.screenshot(path=str(shot_dir / "page-20scans-desktop.png"))

                page_20 = {
                    "n_scans": n_consec_scans,
                    "warm_after_scan": 2,
                    "cancel_btn_on_scan2": cancel_btn_on_scan2,
                    "cancel_btn_ok_on_scan2": ("Cancel" in cancel_btn_on_scan2),
                    "warm": p20_warm,
                    "post": p20_post,
                    "ratios": {
                        "js_heap_ratio": _ratio(p20_post["js_heap_mb"], p20_warm["js_heap_mb"]),
                        "cdp_nodes_ratio": _ratio(p20_post["cdp_nodes"], p20_warm["cdp_nodes"]),
                        "dom_elements_ratio": _ratio(p20_post["dom_elements"], p20_warm["dom_elements"]),
                        "cdp_listeners_ratio": _ratio(p20_post["cdp_listeners"], p20_warm["cdp_listeners"]),
                        "active_timers_ratio": _ratio(p20_post["active_timers"], p20_warm["active_timers"]),
                        "toplist_rows_ratio": _ratio(p20_post["toplist_rows"], p20_warm["toplist_rows"]),
                        "active_blobs_delta": p20_post["active_blobs"] - p20_warm["active_blobs"],
                    },
                }
            finally:
                if ctx2 is not None:
                    ctx2.close()
                stop_proc(proc2, err2, pids_file=pids_file)

            return {
                "non_loopback_requests": non_loopback,
                "page_2h_sim": page_2h,
                "page_20_scans": page_20,
            }
        finally:
            browser.close()
            tmp.cleanup()


def run_suite(
    ultra_src: pathlib.Path,
    asset_cache: pathlib.Path,
    only: set[str] | None = None,
    n_scans: int = 100,
    n_opens: int = 1000,
    n_viewers: int = 100,
    n_hist: int = 108,
    sim_minutes: int = 120,
    n_consec_scans: int = 20,
    shot_dir: pathlib.Path | None = None,
) -> dict:
    stub_srv, stub_port = start_stub_server(asset_cache)
    try:
        res: dict = {
            "ultra_src": str(ultra_src),
            "loadavg_start": read_loadavg(),
            "ts": time.time(),
        }
        if not only or "real" in only:
            t0 = time.monotonic()
            res["real_lifecycle"] = run_real_pipeline_lifecycle(ultra_src, asset_cache, stub_srv)
            print(f"    real_lifecycle done in {time.monotonic() - t0:.1f}s", flush=True)
        if not only or "server" in only:
            t0 = time.monotonic()
            res["server_soak"] = run_server_soak(
                ultra_src, asset_cache, stub_port,
                n_scans=n_scans, n_opens=n_opens, n_viewers=n_viewers, n_hist=n_hist,
            )
            print(f"    server_soak done in {time.monotonic() - t0:.1f}s", flush=True)
        if not only or "page" in only:
            t0 = time.monotonic()
            res["page_soak"] = run_page_soak(
                ultra_src, asset_cache, stub_port,
                sim_minutes=sim_minutes, n_consec_scans=n_consec_scans, shot_dir=shot_dir,
            )
            print(f"    page_soak done in {time.monotonic() - t0:.1f}s", flush=True)
        res["loadavg_end"] = read_loadavg()
        return res
    finally:
        stub_srv.stop()


def _summarize_runs(runs: list[dict]) -> dict:
    """Compute median and worst across repeated runs for all key scoreboard numbers."""
    def _agg(getter):
        vals = []
        for r in runs:
            v = getter(r)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals.append(float(v))
        if not vals:
            return None
        return {"median": round(statistics.median(vals), 2), "worst": round(max(vals), 2), "runs": [round(x, 2) for x in vals]}

    out: dict = {}
    if runs and "real_lifecycle" in runs[0]:
        out["real_lifecycle"] = {
            "stub_reqs_total": _agg(lambda r: r["real_lifecycle"]["stub_reqs_total"]),
            "stub_reqs_peak_per_s": _agg(lambda r: r["real_lifecycle"]["stub_reqs_peak_per_s"]),
            "after_1scan_root_alias_leaks": _agg(lambda r: r["real_lifecycle"]["after_1scan_root_alias_leaks"]),
            "deleted_done_leftovers": _agg(lambda r: len(r["real_lifecycle"]["deleted_done_leftovers"])),
            "deleted_run_leftovers": _agg(lambda r: len(r["real_lifecycle"]["deleted_run_leftovers"])),
            "queued_cancel_ms": _agg(lambda r: r["real_lifecycle"]["queued_cancel_ms"]),
            "queued_cancel_stopped_promptly": all(r["real_lifecycle"]["queued_cancel_stopped_promptly"] for r in runs),
            "sse_closed_on_delete": all(r["real_lifecycle"]["sse_closed_on_delete"] for r in runs),
            "final_child_procs": _agg(lambda r: r["real_lifecycle"]["final_child_procs"]),
            "final_tmp_dir_entries": _agg(lambda r: r["real_lifecycle"]["final_tmp_dir_entries"]),
            "final_tmp_file_leaks": _agg(lambda r: r["real_lifecycle"]["final_tmp_file_leaks"]),
            "next_scan_ok": all(r["real_lifecycle"]["next_scan_ok"] for r in runs),
        }
    if runs and "server_soak" in runs[0]:
        out["server_soak"] = {
            "warm_rss_mb": _agg(lambda r: r["server_soak"]["warm"]["rss_mb"]),
            "post_rss_mb": _agg(lambda r: r["server_soak"]["post"]["rss_mb"]),
            "rss_ratio": _agg(lambda r: r["server_soak"]["ratios"]["rss_ratio"]),
            "warm_threads_os": _agg(lambda r: r["server_soak"]["warm"]["threads_os"]),
            "post_threads_os": _agg(lambda r: r["server_soak"]["post"]["threads_os"]),
            "threads_os_ratio": _agg(lambda r: r["server_soak"]["ratios"]["threads_os_ratio"]),
            "warm_open_fds": _agg(lambda r: r["server_soak"]["warm"]["open_fds"]),
            "post_open_fds": _agg(lambda r: r["server_soak"]["post"]["open_fds"]),
            "open_fds_ratio": _agg(lambda r: r["server_soak"]["ratios"]["open_fds_ratio"]),
            "warm_sessions_in_mem": _agg(lambda r: r["server_soak"]["warm"]["sessions_in_mem"]),
            "post_sessions_in_mem": _agg(lambda r: r["server_soak"]["post"]["sessions_in_mem"]),
            "sessions_ratio": _agg(lambda r: r["server_soak"]["ratios"]["sessions_in_mem_ratio"]),
            "warm_events_in_mem": _agg(lambda r: r["server_soak"]["warm"]["events_in_mem"]),
            "post_events_in_mem": _agg(lambda r: r["server_soak"]["post"]["events_in_mem"]),
            "events_ratio": _agg(lambda r: r["server_soak"]["ratios"]["events_in_mem_ratio"]),
            "post_seen_urls_in_mem": _agg(lambda r: r["server_soak"]["post"]["seen_urls_in_mem"]),
            "post_wall_keep_cache": _agg(lambda r: r["server_soak"]["post"]["wall_keep_cache_entries"]),
            "post_producers_alive": _agg(lambda r: r["server_soak"]["post"]["producers_alive"]),
            "post_tmp_dir_entries": _agg(lambda r: r["server_soak"]["post"]["tmp_dir_entries"]),
            "post_root_alias_leaks": _agg(lambda r: r["server_soak"]["post"]["root_alias_leaks"]),
            "post_tmp_file_leaks": _agg(lambda r: r["server_soak"]["post"]["tmp_file_leaks"]),
            "deleted_leftovers": _agg(lambda r: r["server_soak"]["deleted_leftovers_count"]),
            "warm_p95_ms": _agg(lambda r: r["server_soak"]["warm_lat"]["overall_p95_ms"]),
            "post_p95_ms": _agg(lambda r: r["server_soak"]["post_lat"]["overall_p95_ms"]),
            "p95_ratio": _agg(lambda r: r["server_soak"]["ratios"]["p95_ratio"]),
            "warm_max_ms": _agg(lambda r: r["server_soak"]["warm_lat"]["overall_max_ms"]),
            "post_max_ms": _agg(lambda r: r["server_soak"]["post_lat"]["overall_max_ms"]),
            "max_ratio": _agg(lambda r: r["server_soak"]["ratios"]["max_ratio"]),
            "warm_sessions_p95_ms": _agg(lambda r: r["server_soak"]["warm_lat"]["sessions_p95_ms"]),
            "post_sessions_p95_ms": _agg(lambda r: r["server_soak"]["post_lat"]["sessions_p95_ms"]),
            "parity_ok": all(not r["server_soak"]["parity_diffs"] for r in runs),
            "leid_reconnect_ok": all(r["server_soak"]["leid_reconnect_ok"] for r in runs),
        }
    if runs and "page_soak" in runs[0]:
        out["page_2h_sim"] = {
            "warm_heap_mb": _agg(lambda r: r["page_soak"]["page_2h_sim"]["warm"]["js_heap_mb"]),
            "post_heap_mb": _agg(lambda r: r["page_soak"]["page_2h_sim"]["post"]["js_heap_mb"]),
            "heap_ratio": _agg(lambda r: r["page_soak"]["page_2h_sim"]["ratios"]["js_heap_ratio"]),
            "warm_nodes": _agg(lambda r: r["page_soak"]["page_2h_sim"]["warm"]["cdp_nodes"]),
            "post_nodes": _agg(lambda r: r["page_soak"]["page_2h_sim"]["post"]["cdp_nodes"]),
            "nodes_ratio": _agg(lambda r: r["page_soak"]["page_2h_sim"]["ratios"]["cdp_nodes_ratio"]),
            "warm_listeners": _agg(lambda r: r["page_soak"]["page_2h_sim"]["warm"]["cdp_listeners"]),
            "post_listeners": _agg(lambda r: r["page_soak"]["page_2h_sim"]["post"]["cdp_listeners"]),
            "listeners_ratio": _agg(lambda r: r["page_soak"]["page_2h_sim"]["ratios"]["cdp_listeners_ratio"]),
            "warm_timers": _agg(lambda r: r["page_soak"]["page_2h_sim"]["warm"]["active_timers"]),
            "post_timers": _agg(lambda r: r["page_soak"]["page_2h_sim"]["post"]["active_timers"]),
            "warm_scanlog_lines": _agg(lambda r: r["page_soak"]["page_2h_sim"]["warm"]["scanlog_lines"]),
            "post_scanlog_lines": _agg(lambda r: r["page_soak"]["page_2h_sim"]["post"]["scanlog_lines"]),
        }
        out["page_20_scans"] = {
            "warm_heap_mb": _agg(lambda r: r["page_soak"]["page_20_scans"]["warm"]["js_heap_mb"]),
            "post_heap_mb": _agg(lambda r: r["page_soak"]["page_20_scans"]["post"]["js_heap_mb"]),
            "heap_ratio": _agg(lambda r: r["page_soak"]["page_20_scans"]["ratios"]["js_heap_ratio"]),
            "warm_nodes": _agg(lambda r: r["page_soak"]["page_20_scans"]["warm"]["cdp_nodes"]),
            "post_nodes": _agg(lambda r: r["page_soak"]["page_20_scans"]["post"]["cdp_nodes"]),
            "nodes_ratio": _agg(lambda r: r["page_soak"]["page_20_scans"]["ratios"]["cdp_nodes_ratio"]),
            "warm_listeners": _agg(lambda r: r["page_soak"]["page_20_scans"]["warm"]["cdp_listeners"]),
            "post_listeners": _agg(lambda r: r["page_soak"]["page_20_scans"]["post"]["cdp_listeners"]),
            "listeners_ratio": _agg(lambda r: r["page_soak"]["page_20_scans"]["ratios"]["cdp_listeners_ratio"]),
            "warm_timers": _agg(lambda r: r["page_soak"]["page_20_scans"]["warm"]["active_timers"]),
            "post_timers": _agg(lambda r: r["page_soak"]["page_20_scans"]["post"]["active_timers"]),
            "post_intervals": _agg(lambda r: r["page_soak"]["page_20_scans"]["post"]["active_intervals"]),
            "warm_toplist_rows": _agg(lambda r: r["page_soak"]["page_20_scans"]["warm"]["toplist_rows"]),
            "post_toplist_rows": _agg(lambda r: r["page_soak"]["page_20_scans"]["post"]["toplist_rows"]),
            "warm_blobs": _agg(lambda r: r["page_soak"]["page_20_scans"]["warm"]["active_blobs"]),
            "post_blobs": _agg(lambda r: r["page_soak"]["page_20_scans"]["post"]["active_blobs"]),
            "cancel_btn_ok_on_scan2": all(r["page_soak"]["page_20_scans"]["cancel_btn_ok_on_scan2"] for r in runs),
        }
    return out


def _print_scoreboard(label: str, summ: dict) -> None:
    print(f"\n================ NH4 SCOREBOARD ({label}) ================")
    for sec, metrics in summ.items():
        print(f"\n[{sec}]")
        for k, v in metrics.items():
            if isinstance(v, dict) and "median" in v:
                print(f"  {k:32s}: median={v['median']}  worst={v['worst']}  runs={v['runs']}")
            else:
                print(f"  {k:32s}: {v}")


def main() -> int:
    def _on_term(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    ap = argparse.ArgumentParser(description="NH4 long-running soak & leak benchmark for ultra/.")
    ap.add_argument("--ultra-dir", default=str(ULTRA_SRC), help="Target ultra/ directory to test.")
    ap.add_argument("--compare-ultra", default="", help="Base ultra/ directory for interleaved A/B (base, pr, pr, base).")
    ap.add_argument("--runs", type=int, default=1, help="Runs per side (with --compare-ultra, 2 -> base,pr,pr,base).")
    ap.add_argument("--only", default="", help="Comma subset: real,server,page.")
    ap.add_argument("--scans", type=int, default=100)
    ap.add_argument("--opens", type=int, default=1000)
    ap.add_argument("--viewers", type=int, default=100)
    ap.add_argument("--hist", type=int, default=108)
    ap.add_argument("--sim-minutes", type=int, default=120)
    ap.add_argument("--consec-scans", type=int, default=20)
    ap.add_argument("--shots-dir", default="")
    ap.add_argument("--out", default="", help="Write full JSON output to this path.")
    args = ap.parse_args()

    only = {x.strip() for x in args.only.split(",") if x.strip()} or None
    asset_cache = pathlib.Path(tempfile.gettempdir()) / f"ultra-nh4-assets-{os.getuid()}"
    asset_cache.mkdir(parents=True, exist_ok=True)
    shot_dir = pathlib.Path(args.shots_dir) if args.shots_dir else None

    if args.compare_ultra:
        base_dir = pathlib.Path(args.compare_ultra).resolve()
        pr_dir = pathlib.Path(args.ultra_dir).resolve()
        # Interleaved schedule: base, pr, pr, base, ...
        order = []
        for i in range(args.runs):
            order.extend([("base", base_dir), ("pr", pr_dir)] if i % 2 == 0 else [("pr", pr_dir), ("base", base_dir)])
        by_side: dict[str, list[dict]] = {"base": [], "pr": []}
        for idx, (side, udir) in enumerate(order):
            print(f"\n>>> Interleaved run {idx + 1}/{len(order)}: {side} ({udir})", flush=True)
            sd = (shot_dir / side) if (shot_dir and idx < 2) else None
            r = run_suite(
                udir, asset_cache, only=only,
                n_scans=args.scans, n_opens=args.opens, n_viewers=args.viewers, n_hist=args.hist,
                sim_minutes=args.sim_minutes, n_consec_scans=args.consec_scans, shot_dir=sd,
            )
            by_side[side].append(r)
        out = {
            "mode": "compare",
            "runs_per_side": args.runs,
            "base_summary": _summarize_runs(by_side["base"]),
            "pr_summary": _summarize_runs(by_side["pr"]),
            "base_runs": by_side["base"],
            "pr_runs": by_side["pr"],
        }
        _print_scoreboard("BASE", out["base_summary"])
        _print_scoreboard("PR", out["pr_summary"])
    else:
        pr_dir = pathlib.Path(args.ultra_dir).resolve()
        runs = []
        for i in range(args.runs):
            print(f"\n>>> Run {i + 1}/{args.runs}: {pr_dir}", flush=True)
            sd = shot_dir if (shot_dir and i == 0) else None
            runs.append(run_suite(
                pr_dir, asset_cache, only=only,
                n_scans=args.scans, n_opens=args.opens, n_viewers=args.viewers, n_hist=args.hist,
                sim_minutes=args.sim_minutes, n_consec_scans=args.consec_scans, shot_dir=sd,
            ))
        out = {"mode": "single", "runs_per_side": args.runs, "summary": _summarize_runs(runs), "runs": runs}
        _print_scoreboard("SINGLE", out["summary"])

    if args.out:
        p = pathlib.Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(f"\nWrote {p}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
