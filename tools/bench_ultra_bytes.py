#!/usr/bin/env python3
"""Repeatable wire-bytes benchmark and scoreboard for ultra/ (NBR).

Reuses tools/bench_ultra.py and tools/ultra_bench_common.py (fixtures, local
stub server, server lifecycle, output fingerprinting, viewports, Fast 4G).
Never contacts any external host; runs without .env on 127.0.0.1 only.

Measures exact wire bytes (compressed + headers) and uncompressed body bytes
via a transparent HTTP/1.1 loopback byte-metering proxy plus Chromium CDP
Network events across phone (390x844, 4x CPU + Fast 4G) and desktop (1440x900):
  - landing:      open /
  - demo:         open /s/demoReport01
  - whale:        open /s/whaleRep0001 (+ expand site01.example group)
  - live_scan:    open / -> start stubbed scan for janedoee -> complete
  - idle_landing: leave / open for --idle-s seconds (default 300s = 5 min)
  - idle_whale:   leave /s/whaleRep0001 open for --idle-s seconds
  - session:      single browser context (warm cache): landing -> demo -> whale
  - cpu:          server CPU ms/req and wire bytes for hot endpoints

Usage (on jaka, inside suite-slot):
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_bytes.py --runs 1 --idle-s 300
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_bytes.py --compare-ultra base-ultra --runs 2 --idle-s 60
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import pathlib
import re
import select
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
from collections import defaultdict

_TOOLS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from ultra_bench_common import (
    ROOT,
    diff_outputs,
    free_port,
    output_fingerprint,
    stop_ultra_server as stop_proc,
    write_sitecustomize,
)
from bench_ultra import (
    FAST4G,
    ULTRA_SRC,
    VIEWPORTS,
    copy_ultra_tree,
    populate_demo_and_whale,
    read_loadavg,
    start_stub_server,
    start_ultra_server,
    write_stub_detection_map,
)


def _norm_route(raw_path: str) -> str:
    path = raw_path.split("?", 1)[0] or "/"
    if path.startswith("/s/"):
        return "/s/<slug>"
    if path.startswith("/static/"):
        # Collapse content hashes like /static/app.abc12345.js -> /static/app.<hash>.js
        return re.sub(r"\.[0-9a-f]{6,16}(\.[a-z0-9]+)$", r".<hash>\1", path)
    return path


def _analyze_html_parts(html_bytes: bytes) -> dict:
    """Measure raw and gzipped sizes of HTML shell, CSS, inline JS, __init, __assets."""
    text = html_bytes.decode("utf-8", "replace")
    css_parts = re.findall(r"<style\b[^>]*>(.*?)</style>", text, re.S | re.I)
    css_raw = sum(len(s.encode("utf-8")) for s in css_parts)
    css_gz = len(gzip.compress("".join(css_parts).encode("utf-8"), 6)) if css_parts else 0

    init_raw = init_gz = assets_raw = assets_gz = 0
    js_parts = []
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", text, re.S | re.I):
        attrs, body = m.group(1), m.group(2)
        if 'id="__init"' in attrs or "id=__init" in attrs:
            b = body.encode("utf-8")
            init_raw += len(b)
            init_gz += len(gzip.compress(b, 6))
        elif 'id="__assets"' in attrs or "id=__assets" in attrs:
            b = body.encode("utf-8")
            assets_raw += len(b)
            assets_gz += len(gzip.compress(b, 6))
        elif "src=" not in attrs.lower():
            js_parts.append(body)

    js_raw = sum(len(s.encode("utf-8")) for s in js_parts)
    js_gz = len(gzip.compress("".join(js_parts).encode("utf-8"), 6)) if js_parts else 0
    shell_raw = max(0, len(html_bytes) - css_raw - js_raw - init_raw - assets_raw)
    return {
        "total_raw": len(html_bytes),
        "css_raw": css_raw,
        "css_gz": css_gz,
        "js_raw": js_raw,
        "js_gz": js_gz,
        "jscss_raw": css_raw + js_raw,
        "jscss_gz": len(gzip.compress(("".join(css_parts) + "\n" + "".join(js_parts)).encode("utf-8"), 6))
        if (css_parts or js_parts) else 0,
        "init_raw": init_raw,
        "init_gz": init_gz,
        "assets_raw": assets_raw,
        "assets_gz": assets_gz,
        "shell_raw": shell_raw,
    }


def _parse_sse_frames(buf: bytes) -> tuple[list[tuple[str, int]], bytes]:
    """Extract complete SSE frames from buf -> ([(event_name, raw_bytes)], remainder)."""
    out = []
    while True:
        idx = buf.find(b"\n\n")
        if idx < 0:
            break
        frame = buf[:idx + 2]
        buf = buf[idx + 2:]
        ev = "message"
        stripped = frame.strip()
        if stripped.startswith(b":"):
            ev = stripped.decode("latin1").lstrip(":").strip().split()[0] if stripped[1:].strip() else "comment"
            ev = f":{ev}"
        else:
            for ln in frame.splitlines():
                if ln.startswith(b"event:"):
                    ev = ln[6:].strip().decode("latin1", "replace")
                    break
        out.append((ev, len(frame)))
    return out, buf


class WireMeterProxy:
    """Transparent loopback HTTP/1.1 reverse proxy measuring exact server->client wire bytes.

    Tracks every request's headers, compressed wire body, uncompressed decoded body,
    status code, Content-Encoding, HTML JS/CSS breakdown, and per-event SSE frames.
    Supports tagging epochs (e.g. 'load' vs 'idle') without restarting the server.
    """

    def __init__(self, target_host: str, target_port: int):
        self.target_host = target_host
        self.target_port = target_port
        self.port = free_port()
        self._lock = threading.Lock()
        self.records: list[dict] = []
        self._epoch = "init"
        self._t0 = time.monotonic()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self._sock.listen(128)
        self._sock.settimeout(0.2)
        self._threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._accept_thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._accept_thread.join(timeout=2)

    def set_epoch(self, name: str) -> None:
        with self._lock:
            self._epoch = name

    def reset_records(self, epoch: str = "load") -> None:
        with self._lock:
            self.records.clear()
            self._epoch = epoch
            self._t0 = time.monotonic()

    def _add_record(self, rec: dict) -> None:
        with self._lock:
            self.records.append(rec)

    def snapshot_records(self, epoch: str | None = None) -> list[dict]:
        with self._lock:
            out = []
            for r in self.records:
                if epoch is None or r["epoch"] == epoch:
                    # Copy record + sse_events cleanly
                    c = dict(r)
                    if "sse_events" in r:
                        c["sse_events"] = [dict(x) for x in r["sse_events"]]
                    out.append(c)
            return out

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                csock, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_conn, args=(csock,), daemon=True)
            t.start()
            self._threads.append(t)

    @staticmethod
    def _recv_until(sock: socket.socket, delim: bytes, buf: bytes) -> tuple[bytes | None, bytes]:
        while delim not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                return None, buf
            buf += chunk
        i = buf.index(delim) + len(delim)
        return buf[:i], buf[i:]

    @staticmethod
    def _parse_headers(hdr_block: bytes) -> tuple[str, dict[str, str]]:
        lines = hdr_block.decode("latin1").split("\r\n")
        first = lines[0]
        hdrs = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        return first, hdrs

    def _handle_conn(self, csock: socket.socket) -> None:
        usock = None
        cbuf = b""
        ubuf = b""
        try:
            csock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            usock = socket.create_connection((self.target_host, self.target_port), timeout=15)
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

                # Rewrite Host header to upstream
                out_lines = [req_line]
                for ln in req_hdr.decode("latin1").split("\r\n")[1:]:
                    if not ln:
                        continue
                    if ln.lower().startswith("host:"):
                        out_lines.append(f"Host: {self.target_host}:{self.target_port}")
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
                conn_close = "close" in (resp_hdrs.get("connection") or "").lower() or "close" in (req_hdrs.get("connection") or "").lower()

                with self._lock:
                    cur_epoch = self._epoch
                rec = {
                    "ts": round(time.monotonic() - self._t0, 3),
                    "epoch": cur_epoch,
                    "method": method,
                    "route": _norm_route(full_path),
                    "full_path": full_path,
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
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if enc == "gzip" else None
                html_acc = bytearray() if ctype == "text/html" else None
                sse_buf = b""

                def _feed_body_chunk(chunk: bytes) -> None:
                    nonlocal sse_buf
                    if not chunk:
                        return
                    dec = decomp.decompress(chunk) if decomp is not None else chunk
                    if html_acc is not None:
                        html_acc.extend(dec)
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
                                # Partial/flush chunk without full frame boundary yet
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
                            # trailer + CRLF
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
                        _feed_body_chunk(data)
                elif resp_clen is not None:
                    rem = resp_clen
                    if ubuf:
                        take = ubuf[:rem]
                        ubuf = ubuf[len(take):]
                        rem -= len(take)
                        csock.sendall(take)
                        _feed_body_chunk(take)
                    while rem > 0:
                        c = usock.recv(min(65536, rem))
                        if not c:
                            conn_close = True
                            break
                        rem -= len(c)
                        csock.sendall(c)
                        _feed_body_chunk(c)
                else:
                    # Streaming until EOF (SSE!)
                    if ubuf:
                        csock.sendall(ubuf)
                        _feed_body_chunk(ubuf)
                        ubuf = b""
                    usock.settimeout(0.5)
                    csock.settimeout(0.05)
                    while not self._stop.is_set():
                        # Check if client disconnected
                        try:
                            rdy, _, _ = select.select([usock, csock], [], [], 0.25)
                        except OSError:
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
                            _feed_body_chunk(c)
                    conn_close = True

                if decomp is not None:
                    try:
                        tail = decomp.flush()
                        if tail:
                            if html_acc is not None:
                                html_acc.extend(tail)
                            with self._lock:
                                rec["raw_body_bytes"] += len(tail)
                    except Exception:
                        pass
                if html_acc is not None and html_acc:
                    with self._lock:
                        rec["html_parts"] = _analyze_html_parts(bytes(html_acc))

                if conn_close:
                    break
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            for s in (csock, usock):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


def _summarize_records(records: list[dict], epoch: str | None = None, cdp_cache_hits: int = 0) -> dict:
    """Aggregate wire + raw bytes by route, SSE events, and JS+CSS shipped."""
    by_route = {}
    sse_by_route_event = {}
    jscss_wire = 0
    jscss_raw = 0
    html_parts_first = None

    for r in records:
        if r["ctype"] == "text/event-stream" and epoch is not None:
            # For an SSE connection opened in an earlier epoch, attribute only events from `epoch`
            evs = [e for e in r["sse_events"] if e["epoch"] == epoch]
            hdr = r["wire_hdr_bytes"] if r["epoch"] == epoch else 0
            w_body = sum(e["wire_bytes"] for e in evs)
            r_body = sum(e["raw_bytes"] for e in evs)
            if not evs and hdr == 0:
                continue
            rt = r["route"]
            ent = by_route.setdefault(rt, {
                "reqs": 0, "status_304": 0, "wire_bytes": 0, "wire_hdr_bytes": 0,
                "wire_body_bytes": 0, "raw_body_bytes": 0, "encodings": set(),
            })
            if r["epoch"] == epoch:
                ent["reqs"] += 1
            ent["wire_hdr_bytes"] += hdr
            ent["wire_body_bytes"] += w_body
            ent["wire_bytes"] += hdr + w_body
            ent["raw_body_bytes"] += r_body
            ent["encodings"].add(r["encoding"])
            for e in evs:
                ek = f"{rt} [{e['event']}]"
                se = sse_by_route_event.setdefault(ek, {"count": 0, "wire_bytes": 0, "raw_bytes": 0})
                if e["event"] != "_frag":
                    se["count"] += 1
                se["wire_bytes"] += e["wire_bytes"]
                se["raw_bytes"] += e["raw_bytes"]
            continue

        if epoch is not None and r["epoch"] != epoch:
            continue

        rt = r["route"]
        ent = by_route.setdefault(rt, {
            "reqs": 0, "status_304": 0, "wire_bytes": 0, "wire_hdr_bytes": 0,
            "wire_body_bytes": 0, "raw_body_bytes": 0, "encodings": set(),
        })
        ent["reqs"] += 1
        if r["status"] == 304:
            ent["status_304"] += 1
        wb = r["wire_hdr_bytes"] + r["wire_body_bytes"]
        ent["wire_hdr_bytes"] += r["wire_hdr_bytes"]
        ent["wire_body_bytes"] += r["wire_body_bytes"]
        ent["wire_bytes"] += wb
        ent["raw_body_bytes"] += r["raw_body_bytes"]
        ent["encodings"].add(r["encoding"])

        if r["ctype"] == "text/event-stream":
            for e in r["sse_events"]:
                ek = f"{rt} [{e['event']}]"
                se = sse_by_route_event.setdefault(ek, {"count": 0, "wire_bytes": 0, "raw_bytes": 0})
                if e["event"] != "_frag":
                    se["count"] += 1
                se["wire_bytes"] += e["wire_bytes"]
                se["raw_bytes"] += e["raw_bytes"]

        # Track JS+CSS shipped (inline inside HTML + any external JS/CSS files)
        if r["html_parts"] is not None:
            hp = r["html_parts"]
            if html_parts_first is None:
                html_parts_first = hp
            jscss_raw += hp["jscss_raw"]
            if r["encoding"] == "gzip":
                jscss_wire += hp["jscss_gz"]
            else:
                jscss_wire += hp["jscss_raw"]
        elif r["ctype"] in ("text/css", "application/javascript", "text/javascript") and r["status"] == 200:
            jscss_raw += r["raw_body_bytes"]
            jscss_wire += r["wire_body_bytes"]

    for ent in by_route.values():
        ent["encodings"] = sorted(ent["encodings"])

    total_wire = sum(e["wire_bytes"] for e in by_route.values())
    total_raw = sum(e["raw_body_bytes"] for e in by_route.values())
    total_reqs = sum(e["reqs"] for e in by_route.values())
    total_304 = sum(e["status_304"] for e in by_route.values())
    return {
        "total_wire_bytes": total_wire,
        "total_raw_bytes": total_raw,
        "total_reqs": total_reqs,
        "status_304": total_304,
        "cdp_cache_hits": cdp_cache_hits,
        "jscss_wire_bytes": jscss_wire,
        "jscss_raw_bytes": jscss_raw,
        "html_parts": html_parts_first,
        "by_route": by_route,
        "sse_events": sse_by_route_event,
    }


def _attach_cdp_guards(ctx, page, non_loopback: list, cache_hits: list, throttle: bool):
    def _on_req(req):
        u = urllib.parse.urlparse(req.url)
        if u.scheme in ("http", "https") and (u.hostname or "").lower() != "127.0.0.1":
            non_loopback.append(req.url)

    page.on("request", _on_req)
    cdp = ctx.new_cdp_session(page)
    cdp.send("Network.enable")

    def _on_resp(params):
        resp = params.get("response") or {}
        if resp.get("fromDiskCache") or resp.get("fromMemoryCache"):
            cache_hits.append(resp.get("url", ""))

    cdp.on("Network.responseReceived", _on_resp)
    if throttle:
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
        cdp.send("Network.emulateNetworkConditions", FAST4G)
    return cdp


def _wait_report_ready(page, expect: dict):
    page.evaluate(
        """(expect) => new Promise((resolve, reject) => {
            let settled = false, timer = null, poll = null;
            const done = (err) => {
                if (settled) return;
                settled = true; clearTimeout(timer); clearInterval(poll);
                if (err) reject(err); else resolve();
            };
            timer = setTimeout(() => done(new Error('report timed out')), 45000);
            const parseNum = s => parseInt(String(s || '').replace(/[^0-9]/g, ''), 10) || 0;
            const check = () => {
                const isDone = document.body && document.body.classList.contains('phase-done');
                const hNum = parseNum(document.getElementById('h_leaks')?.textContent);
                const sNum = parseNum(document.getElementById('h_sites')?.textContent);
                const groupsOk = document.querySelectorAll('#groups details.lg').length >= expect.domains;
                let shotsOk = true;
                if (expect.gallery > 0) {
                    shotsOk = document.querySelectorAll('#shotgrid .shot').length >= expect.gallery;
                }
                if (isDone && hNum === expect.total && sNum === expect.domains && groupsOk && shotsOk) {
                    done(null);
                }
            };
            poll = setInterval(check, 100);
            check();
        })""",
        expect,
    )


def _start_proxied_server(ultra_dir: pathlib.Path, scan_enabled: bool, stub_port: int, shim_dir: pathlib.Path):
    proc, err_fh, err_path, base = start_ultra_server(
        ultra_dir, scan_enabled=scan_enabled, stub_port=stub_port, shim_dir=shim_dir
    )
    sp = urllib.parse.urlsplit(base)
    proxy = WireMeterProxy("127.0.0.1", sp.port)
    proxy.start()
    return proc, err_fh, err_path, proxy, base


def _measure_landing_and_idle(browser, ultra_dir, shim_dir, stub_port, vp_name, vp_size, throttle,
                              idle_s: int, shot_dir: pathlib.Path | None = None):
    proc, err_fh, _, proxy, _ = _start_proxied_server(ultra_dir, False, stub_port, shim_dir)
    non_loopback, cache_hits = [], []
    ctx = None
    try:
        proxy.reset_records("load")
        ctx = browser.new_context(viewport=vp_size)
        page = ctx.new_page()
        _attach_cdp_guards(ctx, page, non_loopback, cache_hits, throttle)
        page.goto(f"{proxy.base_url}/", wait_until="load", timeout=30000)
        page.wait_for_selector("#sesslist .sessrow", timeout=15000)
        page.wait_for_timeout(1200)
        if shot_dir is not None:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"landing-{vp_name}.png"))
        load_res = _summarize_records(proxy.snapshot_records(), epoch="load", cdp_cache_hits=len(cache_hits))

        idle_res = None
        if idle_s > 0:
            c0 = len(cache_hits)
            proxy.set_epoch("idle")
            page.wait_for_timeout(idle_s * 1000)
            idle_res = _summarize_records(proxy.snapshot_records(), epoch="idle", cdp_cache_hits=len(cache_hits) - c0)
            idle_res["idle_s"] = idle_s

        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")
        return load_res, idle_res
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        proxy.stop()
        stop_proc(proc, err_fh)


def _measure_report_and_idle(browser, ultra_dir, shim_dir, stub_port, slug, expect, vp_name, vp_size, throttle,
                             idle_s: int, expand_dom: str = "", shot_dir: pathlib.Path | None = None, name: str = "report"):
    proc, err_fh, _, proxy, _ = _start_proxied_server(ultra_dir, False, stub_port, shim_dir)
    non_loopback, cache_hits = [], []
    ctx = None
    try:
        proxy.reset_records("load")
        ctx = browser.new_context(viewport=vp_size)
        page = ctx.new_page()
        _attach_cdp_guards(ctx, page, non_loopback, cache_hits, throttle)
        page.goto(f"{proxy.base_url}/s/{slug}", wait_until="domcontentloaded", timeout=45000)
        _wait_report_ready(page, expect)
        # Wait 2.5s so the results card popup (/qr) and initial media settle
        page.wait_for_timeout(2500)
        if shot_dir is not None:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"{name}-{vp_name}.png"))
            if page.locator("#cardpop.show").count() > 0:
                page.click("#cardclose")
                page.wait_for_timeout(150)
                page.screenshot(path=str(shot_dir / f"{name}-{vp_name}-report.png"))
        elif page.locator("#cardpop.show").count() > 0:
            page.click("#cardclose")

        if expand_dom:
            det = page.locator(f'#groups details[data-dom="{expand_dom}"] summary')
            if det.count() > 0:
                det.first.click()
                page.wait_for_timeout(600)

        load_res = _summarize_records(proxy.snapshot_records(), epoch="load", cdp_cache_hits=len(cache_hits))

        idle_res = None
        if idle_s > 0:
            c0 = len(cache_hits)
            proxy.set_epoch("idle")
            page.wait_for_timeout(idle_s * 1000)
            idle_res = _summarize_records(proxy.snapshot_records(), epoch="idle", cdp_cache_hits=len(cache_hits) - c0)
            idle_res["idle_s"] = idle_s

        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")
        return load_res, idle_res
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        proxy.stop()
        stop_proc(proc, err_fh)


def _measure_live_scan_bytes(browser, shim_dir, stub_port, vp_name, vp_size, throttle,
                             ultra_src: pathlib.Path, shot_dir: pathlib.Path | None = None):
    tmp = tempfile.TemporaryDirectory(prefix="ultra-nbr-live-")
    ultra_dir = pathlib.Path(tmp.name) / "ultra"
    copy_ultra_tree(ultra_dir, ultra_src=ultra_src)
    write_stub_detection_map(ultra_dir, n_hosts=12)
    proc, err_fh, _, proxy, raw_base = _start_proxied_server(ultra_dir, True, stub_port, shim_dir)
    non_loopback, cache_hits = [], []
    ctx = None
    try:
        proxy.reset_records("live")
        ctx = browser.new_context(viewport=vp_size)
        page = ctx.new_page()
        _attach_cdp_guards(ctx, page, non_loopback, cache_hits, throttle)
        page.goto(f"{proxy.base_url}/", wait_until="load", timeout=30000)
        page.wait_for_selector("#scanhandle:visible", timeout=15000)
        page.fill("#scanhandle", "janedoee")
        page.click("#scango")
        page.wait_for_function("() => document.body.classList.contains('scandone')", timeout=90000)
        slug = page.evaluate("() => (location.pathname.match(/^\\/s\\/([A-Za-z0-9_-]+)/) || [])[1] || ''")
        # Wait for final phase=done report to settle
        for _ in range(60):
            st = json.loads(urllib.request.urlopen(f"{raw_base}/api/state?job={slug}", timeout=10).read())
            if not (st.get("scan") or {}).get("running") and (st.get("report") or {}).get("phase") == "done":
                break
            time.sleep(0.1)
        page.wait_for_timeout(2000)
        if shot_dir is not None:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"live-{vp_name}-done.png"))

        links_txt = urllib.request.urlopen(f"{raw_base}/api/links?job={slug}", timeout=10).read().decode("utf-8")
        links = sorted(ln.strip() for ln in links_txt.splitlines() if ln.strip() and not ln.startswith("#"))
        golden = output_fingerprint(st, links)
        res = _summarize_records(proxy.snapshot_records(), epoch="live", cdp_cache_hits=len(cache_hits))
        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")
        return res, golden
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        proxy.stop()
        stop_proc(proc, err_fh)
        tmp.cleanup()


def _measure_warm_session(browser, ultra_dir, shim_dir, stub_port, vp_name, vp_size, throttle):
    """Single browser context navigating landing -> demo -> whale (tests browser caching of static assets)."""
    proc, err_fh, _, proxy, _ = _start_proxied_server(ultra_dir, False, stub_port, shim_dir)
    non_loopback, cache_hits = [], []
    ctx = None
    try:
        ctx = browser.new_context(viewport=vp_size)
        page = ctx.new_page()
        _attach_cdp_guards(ctx, page, non_loopback, cache_hits, throttle)

        proxy.reset_records("s_landing")
        page.goto(f"{proxy.base_url}/", wait_until="load", timeout=30000)
        page.wait_for_selector("#sesslist .sessrow", timeout=15000)
        page.wait_for_timeout(800)

        proxy.set_epoch("s_demo")
        page.goto(f"{proxy.base_url}/s/demoReport01", wait_until="domcontentloaded", timeout=45000)
        _wait_report_ready(page, {"total": 65, "domains": 4, "gallery": 0})
        page.wait_for_timeout(1800)

        proxy.set_epoch("s_whale")
        page.goto(f"{proxy.base_url}/s/whaleRep0001", wait_until="domcontentloaded", timeout=45000)
        _wait_report_ready(page, {"total": 10000, "domains": 60, "gallery": 40})
        page.wait_for_timeout(2000)

        recs = proxy.snapshot_records()
        out = {
            "total": _summarize_records(recs, epoch=None, cdp_cache_hits=len(cache_hits)),
            "landing": _summarize_records(recs, epoch="s_landing"),
            "demo": _summarize_records(recs, epoch="s_demo"),
            "whale": _summarize_records(recs, epoch="s_whale"),
        }
        ctx.close()
        ctx = None
        if non_loopback:
            raise RuntimeError(f"non-loopback requests: {non_loopback[:5]}")
        return out
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        proxy.stop()
        stop_proc(proc, err_fh)


def _read_proc_cpu_s(pid: int) -> float | None:
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        # Fields after comm ') '
        rest = stat.rsplit(") ", 1)[1].split()
        utime = int(rest[11])
        stime = int(rest[12])
        hz = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        return (utime + stime) / float(hz)
    except Exception:
        return None


def _measure_server_cpu(ultra_dir: pathlib.Path, shim_dir: pathlib.Path, iters: int = 40) -> dict:
    """Measure server CPU ms/req and wire bytes across hot endpoints (checking gzip/cache CPU budget)."""
    proc, err_fh, _, base = start_ultra_server(ultra_dir, scan_enabled=False, shim_dir=shim_dir)
    try:
        # Warm hydration once
        urllib.request.urlopen(f"{base}/s/whaleRep0001", timeout=15).read()
        urllib.request.urlopen(f"{base}/api/sessions", timeout=10).read()
        urllib.request.urlopen(f"{base}/api/state?job=whaleRep0001", timeout=10).read()
        urllib.request.urlopen(f"{base}/api/assets?job=whaleRep0001", timeout=10).read()

        endpoints = [
            ("landing_html", "/", {"Accept-Encoding": "gzip"}),
            ("whale_html", "/s/whaleRep0001", {"Accept-Encoding": "gzip"}),
            ("demo_html", "/s/demoReport01", {"Accept-Encoding": "gzip"}),
            ("api_state_whale", "/api/state?job=whaleRep0001", {"Accept-Encoding": "gzip"}),
            ("api_state_landing", "/api/state", {"Accept-Encoding": "gzip"}),
            ("api_sessions", "/api/sessions", {"Accept-Encoding": "gzip"}),
            ("api_assets_whale", "/api/assets?job=whaleRep0001", {"Accept-Encoding": "gzip"}),
            ("api_domain_links", "/api/domain-links?job=whaleRep0001&d=site01.example", {"Accept-Encoding": "gzip"}),
            ("api_replay_media", "/api/replay-media?job=whaleRep0001", {"Accept-Encoding": "gzip"}),
            ("asset_w520", "/asset?p=webscans/webscan_whale_gallery_imgs/site01-example.jpg&w=520",
             {"Accept": "image/webp,image/*,*/*"}),
        ]
        out = {}
        for name, path, hdrs in endpoints:
            # First fetch to inspect ETag if any
            req0 = urllib.request.Request(base + path, headers=hdrs)
            with urllib.request.urlopen(req0, timeout=15) as r0:
                b0 = r0.read()
                enc = r0.headers.get("Content-Encoding") or "identity"
                ctype = (r0.headers.get("Content-Type") or "").split(";")[0]
                etag = r0.headers.get("ETag") or ""
                raw_len = len(gzip.decompress(b0)) if enc == "gzip" else len(b0)

            c0 = _read_proc_cpu_s(proc.pid)
            t0 = time.perf_counter()
            for _ in range(iters):
                req = urllib.request.Request(base + path, headers=hdrs)
                with urllib.request.urlopen(req, timeout=15) as r:
                    r.read()
            wall_ms = (time.perf_counter() - t0) * 1000.0 / iters
            c1 = _read_proc_cpu_s(proc.pid)
            cpu_ms = round(((c1 - c0) * 1000.0 / iters), 3) if (c0 is not None and c1 is not None) else None

            rec = {
                "wire_body_bytes": len(b0),
                "raw_body_bytes": raw_len,
                "encoding": enc,
                "ctype": ctype,
                "etag": bool(etag),
                "wall_ms_per_req": round(wall_ms, 3),
                "cpu_ms_per_req": cpu_ms,
            }
            if etag:
                hdrs304 = dict(hdrs, **{"If-None-Match": etag})
                try:
                    urllib.request.urlopen(urllib.request.Request(base + path, headers=hdrs304), timeout=15)
                    rec["supports_304"] = False
                except urllib.error.HTTPError as e:
                    rec["supports_304"] = (e.code == 304)
            else:
                rec["supports_304"] = False
            out[name] = rec
        return out
    finally:
        stop_proc(proc, err_fh)


def _schedule(compare: bool, runs_per_side: int):
    if not compare:
        return ["pr"] * max(1, runs_per_side)
    order = []
    rem = max(1, runs_per_side)
    while rem >= 2:
        order.extend(["base", "pr", "pr", "base"])
        rem -= 2
    if rem == 1:
        order.extend(["base", "pr"])
    return order


def _med_worst(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return {"median": None, "worst": None, "runs": []}
    return {
        "median": round(statistics.median(vals), 1),
        "worst": round(max(vals), 1),
        "runs": [round(v, 1) for v in vals],
    }


def _agg_flow(rows: list[dict]) -> dict:
    if not rows:
        return {}
    return {
        "wire_bytes": _med_worst([r["total_wire_bytes"] for r in rows]),
        "raw_bytes": _med_worst([r["total_raw_bytes"] for r in rows]),
        "jscss_wire_bytes": _med_worst([r["jscss_wire_bytes"] for r in rows]),
        "jscss_raw_bytes": _med_worst([r["jscss_raw_bytes"] for r in rows]),
        "reqs": _med_worst([r["total_reqs"] for r in rows]),
        "status_304": _med_worst([r["status_304"] for r in rows]),
        "cdp_cache_hits": _med_worst([r["cdp_cache_hits"] for r in rows]),
        "run0": rows[0],
    }


def _kb(n) -> str:
    if n is None:
        return "n/a"
    return f"{n / 1024.0:,.1f} KB"


def print_scoreboard(res: dict):
    compare = res["compare"]
    hdr = f"INTERLEAVED A/B ({res['order']})" if compare else f"BASELINE ({res['runs_per_side']} runs)"
    print(f"\n=== NBR Wire-Bytes Scoreboard — {hdr}, idle={res['idle_s']}s, load={res['loadavg_start']}->{res['loadavg_end']}, elapsed={res['elapsed_s']}s ===")

    flows = [f for f in ("landing", "demo", "whale", "live_scan", "idle_landing", "idle_whale", "session")
             if f in res["pr"].get("flows", {})]

    print("\n## Summary by Flow & Viewport (median / worst wire KB, raw KB, JS+CSS wire/raw KB)")
    for vp in ("phone", "desktop"):
        print(f"\n### Viewport: {vp}")
        if compare:
            print("| Flow | Base Wire (med/max) | PR Wire (med/max) | Wire Delta | Base JS+CSS (wire/raw) | PR JS+CSS (wire/raw) | Reqs (B→P, 304) |")
            print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        else:
            print("| Flow | Wire KB (med/max) | Raw KB (med) | JS+CSS Wire / Raw | Reqs (304 / cache) |")
            print("| --- | ---: | ---: | ---: | ---: |")
        tot_b = tot_p = 0.0
        for fl in flows:
            pd = res["pr"]["flows"][fl].get(vp)
            if not pd:
                continue
            pw = pd["wire_bytes"]["median"] or 0
            if fl != "session":
                tot_p += pw
            if compare:
                bd = res["base"]["flows"][fl].get(vp)
                bw = bd["wire_bytes"]["median"] or 0
                if fl != "session":
                    tot_b += bw
                pct = ((pw - bw) / bw * 100.0) if bw else 0.0
                print(
                    f"| `{fl}` | {_kb(bw)} / {_kb(bd['wire_bytes']['worst'])} "
                    f"| {_kb(pw)} / {_kb(pd['wire_bytes']['worst'])} "
                    f"| {pct:+.1f}% "
                    f"| {_kb(bd['jscss_wire_bytes']['median'])} / {_kb(bd['jscss_raw_bytes']['median'])} "
                    f"| {_kb(pd['jscss_wire_bytes']['median'])} / {_kb(pd['jscss_raw_bytes']['median'])} "
                    f"| {int(bd['reqs']['median'])}→{int(pd['reqs']['median'])} ({int(pd['status_304']['median'])}) |"
                )
            else:
                print(
                    f"| `{fl}` | {_kb(pw)} / {_kb(pd['wire_bytes']['worst'])} "
                    f"| {_kb(pd['raw_bytes']['median'])} "
                    f"| {_kb(pd['jscss_wire_bytes']['median'])} / {_kb(pd['jscss_raw_bytes']['median'])} "
                    f"| {int(pd['reqs']['median'])} ({int(pd['status_304']['median'])} / {int(pd['cdp_cache_hits']['median'])}) |"
                )
        if compare and tot_b:
            print(f"| **TOTAL (excl. session)** | **{_kb(tot_b)}** | **{_kb(tot_p)}** | **{(tot_p - tot_b) / tot_b * 100.0:+.1f}%** | | | |")
        elif not compare:
            print(f"| **TOTAL (excl. session)** | **{_kb(tot_p)}** | | | |")

    # Detailed per-route breakdown for PR (or baseline) run0 on phone & desktop
    print("\n## Route & Trigger Breakdown (run0, PR/current)")
    for vp in ("phone", "desktop"):
        for fl in flows:
            pd = res["pr"]["flows"][fl].get(vp)
            if not pd or not pd.get("run0"):
                continue
            r0 = pd["run0"]
            print(f"\n### `{fl}` ({vp}) — wire {_kb(r0['total_wire_bytes'])}, raw {_kb(r0['total_raw_bytes'])}, JS+CSS {_kb(r0['jscss_wire_bytes'])} wire / {_kb(r0['jscss_raw_bytes'])} raw")
            if r0.get("html_parts"):
                hp = r0["html_parts"]
                print(
                    f"  HTML breakdown: total_raw={_kb(hp['total_raw'])}, shell={_kb(hp['shell_raw'])}, "
                    f"CSS={_kb(hp['css_raw'])} ({_kb(hp['css_gz'])} gz), "
                    f"JS={_kb(hp['js_raw'])} ({_kb(hp['js_gz'])} gz), "
                    f"__init={_kb(hp['init_raw'])} ({_kb(hp['init_gz'])} gz), "
                    f"__assets={_kb(hp['assets_raw'])} ({_kb(hp['assets_gz'])} gz)"
                )
            print("| Route | Reqs | 304 | Enc | Wire KB | Raw KB | Share |")
            print("| --- | ---: | ---: | --- | ---: | ---: | ---: |")
            tot = max(1, r0["total_wire_bytes"])
            for rt, info in sorted(r0["by_route"].items(), key=lambda kv: -kv[1]["wire_bytes"]):
                enc = ",".join(info["encodings"])
                print(
                    f"| `{rt}` | {info['reqs']} | {info['status_304']} | {enc} "
                    f"| {_kb(info['wire_bytes'])} | {_kb(info['raw_body_bytes'])} | {info['wire_bytes'] * 100.0 / tot:.1f}% |"
                )
            if r0.get("sse_events"):
                print("  SSE events:")
                for ek, ev in sorted(r0["sse_events"].items(), key=lambda kv: -kv[1]["wire_bytes"]):
                    print(f"    {ek:34s}: count={ev['count']:4d}  wire={_kb(ev['wire_bytes']):>9s}  raw={_kb(ev['raw_bytes']):>9s}")

    if "cpu" in res["pr"]:
        print("\n## Server CPU & Endpoint Profile (ms/req on server process)")
        pcpu = res["pr"]["cpu"]
        bcpu = res["base"]["cpu"] if compare else None
        if compare:
            print("| Endpoint | Base wire | PR wire | Delta | Base CPU ms | PR CPU ms | 304 |")
            print("| --- | ---: | ---: | ---: | ---: | ---: | --- |")
            for k, pv in pcpu.items():
                bv = bcpu[k]
                bw, pw = bv["wire_body_bytes"], pv["wire_body_bytes"]
                pct = ((pw - bw) / bw * 100.0) if bw else 0.0
                print(f"| `{k}` | {_kb(bw)} | {_kb(pw)} | {pct:+.1f}% | {bv['cpu_ms_per_req']} | {pv['cpu_ms_per_req']} | {pv['supports_304']} |")
        else:
            print("| Endpoint | Enc | Wire | Raw | Wall ms | CPU ms | ETag/304 |")
            print("| --- | --- | ---: | ---: | ---: | ---: | --- |")
            for k, pv in pcpu.items():
                print(f"| `{k}` | {pv['encoding']} | {_kb(pv['wire_body_bytes'])} | {_kb(pv['raw_body_bytes'])} | {pv['wall_ms_per_req']} | {pv['cpu_ms_per_req']} | {pv['etag']}/{pv['supports_304']} |")


def run_bench(args):
    from playwright.sync_api import sync_playwright

    prev_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    t0 = time.perf_counter()
    compare = bool(args.compare_ultra)
    sides = ("base", "pr") if compare else ("pr",)
    order = _schedule(compare, args.runs)
    want_flows = set(args.flows.split(",")) if args.flows != "all" else {
        "landing", "demo", "whale", "live_scan", "idle_landing", "idle_whale", "session", "cpu"
    }

    tmp = tempfile.TemporaryDirectory(prefix="ultra-nbr-bench-")
    tmp_path = pathlib.Path(tmp.name)
    asset_cache = tmp_path / "asset_cache"
    shim_dir = tmp_path / "shim"
    write_sitecustomize(shim_dir, bin_dir=tmp_path / "bin")

    srcs = {"pr": pathlib.Path(args.ultra_dir).resolve() if args.ultra_dir else ULTRA_SRC}
    if compare:
        srcs["base"] = pathlib.Path(args.compare_ultra).resolve()

    dirs = {}
    for side in sides:
        d = tmp_path / f"ultra_{side}"
        copy_ultra_tree(d, ultra_src=srcs[side])
        populate_demo_and_whale(d, asset_cache)
        dirs[side] = d

    res = {
        "compare": compare,
        "runs_per_side": args.runs,
        "order": order,
        "idle_s": args.idle_s,
        "loadavg_start": read_loadavg(),
        "errors": [],
    }
    for side in sides:
        res[side] = {"flows": {}}

    stub_srv = None
    goldens = {}
    had_err = False
    try:
        if "cpu" in want_flows:
            cpu_samples = {s: [] for s in sides}
            for side in order:
                cpu_samples[side].append(_measure_server_cpu(dirs[side], shim_dir, iters=args.cpu_iters))
            for side in sides:
                # Aggregate median CPU ms & wire bytes per endpoint
                agg = {}
                for k in cpu_samples[side][0]:
                    s0 = cpu_samples[side][0][k]
                    cpus = [x[k]["cpu_ms_per_req"] for x in cpu_samples[side] if x[k]["cpu_ms_per_req"] is not None]
                    walls = [x[k]["wall_ms_per_req"] for x in cpu_samples[side]]
                    agg[k] = dict(s0)
                    agg[k]["cpu_ms_per_req"] = round(statistics.median(cpus), 3) if cpus else None
                    agg[k]["wall_ms_per_req"] = round(statistics.median(walls), 3)
                res[side]["cpu"] = agg

        need_browser = bool(want_flows - {"cpu"})
        if need_browser:
            stub_srv, stub_port = start_stub_server(asset_cache)
            launch_args = ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"]
            vps = [v for v in VIEWPORTS if args.viewport == "all" or v[0] == args.viewport]

            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch(headless=True, args=launch_args)
                except Exception:
                    browser = pw.chromium.launch(headless=True, channel="chrome", args=launch_args)

                # 1. Landing & Whale (+ optional parallel idle when idle_s > 0)
                idle_l = args.idle_s if "idle_landing" in want_flows else 0
                idle_w = args.idle_s if "idle_whale" in want_flows else 0
                if (idle_l > 0 or idle_w > 0) and args.flows in ("idle_landing,idle_whale", "idle_landing", "idle_whale"):
                    # Run phone + desktop idle scenarios side by side (max 4 workers) so 5-min idle finishes in ~5 min.
                    import concurrent.futures

                    def _idle_worker(kind: str, side: str, vp_name: str, vp_size: dict, throttle: bool):
                        with sync_playwright() as pw_w:
                            try:
                                br_w = pw_w.chromium.launch(headless=True, args=launch_args)
                            except Exception:
                                br_w = pw_w.chromium.launch(headless=True, channel="chrome", args=launch_args)
                            try:
                                if kind == "landing":
                                    return _measure_landing_and_idle(
                                        br_w, dirs[side], shim_dir, stub_port, vp_name, vp_size, throttle,
                                        idle_s=idle_l, shot_dir=None,
                                    )
                                return _measure_report_and_idle(
                                    br_w, dirs[side], shim_dir, stub_port, "whaleRep0001",
                                    {"total": 10000, "domains": 60, "gallery": 40},
                                    vp_name, vp_size, throttle, idle_s=idle_w,
                                    expand_dom="site01.example", shot_dir=None, name="whale",
                                )
                            finally:
                                br_w.close()

                    for side in sides:
                        if idle_l > 0:
                            res[side]["flows"]["landing"] = {}
                            res[side]["flows"]["idle_landing"] = {}
                        if idle_w > 0:
                            res[side]["flows"]["whale"] = {}
                            res[side]["flows"]["idle_whale"] = {}

                    buckets = {
                        (k, s, vp[0]): ([], [])
                        for k in (("landing",) if idle_l > 0 else ()) + (("whale",) if idle_w > 0 else ())
                        for s in sides for vp in vps
                    }
                    for side in order:
                        jobs = []
                        if idle_l > 0:
                            for vp_name, vp_size, throttle in vps:
                                jobs.append(("landing", side, vp_name, vp_size, throttle))
                        if idle_w > 0:
                            for vp_name, vp_size, throttle in vps:
                                jobs.append(("whale", side, vp_name, vp_size, throttle))
                        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(jobs))) as ex:
                            futs = {ex.submit(_idle_worker, *j): j for j in jobs}
                            for fut, (kind, s, vp_name, _, _) in futs.items():
                                l_res, i_res = fut.result()
                                buckets[(kind, s, vp_name)][0].append(l_res)
                                buckets[(kind, s, vp_name)][1].append(i_res)

                    for (kind, side, vp_name), (l_rows, i_rows) in buckets.items():
                        res[side]["flows"][kind][vp_name] = _agg_flow(l_rows)
                        res[side]["flows"][f"idle_{kind}"][vp_name] = _agg_flow(i_rows)
                else:
                    if "landing" in want_flows or "idle_landing" in want_flows:
                        for side in sides:
                            res[side]["flows"]["landing"] = {}
                            if idle_l > 0:
                                res[side]["flows"]["idle_landing"] = {}
                        for vp_name, vp_size, throttle in vps:
                            b_load = {s: [] for s in sides}
                            b_idle = {s: [] for s in sides}
                            seen_shot = set()
                            for side in order:
                                sd = None
                                if args.out and side not in seen_shot:
                                    seen_shot.add(side)
                                    sd = pathlib.Path(args.out) / (side if compare else "")
                                l_res, i_res = _measure_landing_and_idle(
                                    browser, dirs[side], shim_dir, stub_port, vp_name, vp_size, throttle,
                                    idle_s=idle_l, shot_dir=sd,
                                )
                                b_load[side].append(l_res)
                                if i_res is not None:
                                    b_idle[side].append(i_res)
                            for side in sides:
                                res[side]["flows"]["landing"][vp_name] = _agg_flow(b_load[side])
                                if idle_l > 0:
                                    res[side]["flows"]["idle_landing"][vp_name] = _agg_flow(b_idle[side])

                    # 2. Demo report
                    if "demo" in want_flows:
                        for side in sides:
                            res[side]["flows"]["demo"] = {}
                        expect_demo = {"total": 65, "domains": 4, "gallery": 0}
                        for vp_name, vp_size, throttle in vps:
                            b_load = {s: [] for s in sides}
                            seen_shot = set()
                            for side in order:
                                sd = None
                                if args.out and side not in seen_shot:
                                    seen_shot.add(side)
                                    sd = pathlib.Path(args.out) / (side if compare else "")
                                l_res, _ = _measure_report_and_idle(
                                    browser, dirs[side], shim_dir, stub_port, "demoReport01", expect_demo,
                                    vp_name, vp_size, throttle, idle_s=0, shot_dir=sd, name="demo",
                                )
                                b_load[side].append(l_res)
                            for side in sides:
                                res[side]["flows"]["demo"][vp_name] = _agg_flow(b_load[side])

                    # 3. Whale report (+ optional idle_whale)
                    if "whale" in want_flows or "idle_whale" in want_flows:
                        for side in sides:
                            res[side]["flows"]["whale"] = {}
                            if idle_w > 0:
                                res[side]["flows"]["idle_whale"] = {}
                        expect_whale = {"total": 10000, "domains": 60, "gallery": 40}
                        for vp_name, vp_size, throttle in vps:
                            b_load = {s: [] for s in sides}
                            b_idle = {s: [] for s in sides}
                            seen_shot = set()
                            for side in order:
                                sd = None
                                if args.out and side not in seen_shot:
                                    seen_shot.add(side)
                                    sd = pathlib.Path(args.out) / (side if compare else "")
                                l_res, i_res = _measure_report_and_idle(
                                    browser, dirs[side], shim_dir, stub_port, "whaleRep0001", expect_whale,
                                    vp_name, vp_size, throttle, idle_s=idle_w, expand_dom="site01.example",
                                    shot_dir=sd, name="whale",
                                )
                                b_load[side].append(l_res)
                                if i_res is not None:
                                    b_idle[side].append(i_res)
                            for side in sides:
                                res[side]["flows"]["whale"][vp_name] = _agg_flow(b_load[side])
                                if idle_w > 0:
                                    res[side]["flows"]["idle_whale"][vp_name] = _agg_flow(b_idle[side])

                # 4. Full stubbed live scan
                if "live_scan" in want_flows:
                    for side in sides:
                        res[side]["flows"]["live_scan"] = {}
                    for vp_name, vp_size, throttle in vps:
                        b_live = {s: [] for s in sides}
                        seen_shot = set()
                        for side in order:
                            sd = None
                            if args.out and side not in seen_shot:
                                seen_shot.add(side)
                                sd = pathlib.Path(args.out) / (side if compare else "")
                            l_res, g_out = _measure_live_scan_bytes(
                                browser, shim_dir, stub_port, vp_name, vp_size, throttle,
                                ultra_src=srcs[side], shot_dir=sd,
                            )
                            b_live[side].append(l_res)
                            if side not in goldens:
                                goldens[side] = g_out
                        for side in sides:
                            res[side]["flows"]["live_scan"][vp_name] = _agg_flow(b_live[side])

                # 5. Warm single-context multi-page session (landing -> demo -> whale)
                if "session" in want_flows:
                    for side in sides:
                        res[side]["flows"]["session"] = {}
                    for vp_name, vp_size, throttle in vps:
                        b_sess = {s: [] for s in sides}
                        for side in order:
                            s_out = _measure_warm_session(
                                browser, dirs[side], shim_dir, stub_port, vp_name, vp_size, throttle
                            )
                            b_sess[side].append(s_out["total"])
                        for side in sides:
                            res[side]["flows"]["session"][vp_name] = _agg_flow(b_sess[side])

                browser.close()
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        if stub_srv is not None:
            stub_srv.stop()
        tmp.cleanup()

    res["loadavg_end"] = read_loadavg()
    res["elapsed_s"] = round(time.perf_counter() - t0, 1)

    if compare and "base" in goldens and "pr" in goldens:
        diffs = diff_outputs(goldens["base"], goldens["pr"])
        res["golden_match"] = not diffs
        if diffs:
            had_err = True
            res["errors"].append(f"GOLDEN MISMATCH: {', '.join(diffs)}")

    if args.json:
        jp = pathlib.Path(args.json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(res, indent=2), encoding="utf-8")

    print_scoreboard(res)
    if had_err:
        for e in res["errors"]:
            print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    return res


def main():
    ap = argparse.ArgumentParser(description="Repeatable wire-bytes benchmark for ultra/ (NBR).")
    ap.add_argument("--flows", default="all",
                    help="Comma list of flows: landing,demo,whale,live_scan,idle_landing,idle_whale,session,cpu (default: all)")
    ap.add_argument("--viewport", choices=["all", "phone", "desktop"], default="all")
    ap.add_argument("--runs", type=int, default=1, help="Runs per side (ABBA interleaved with --compare-ultra)")
    ap.add_argument("--idle-s", type=int, default=300, help="Seconds for idle_landing/idle_whale (default: 300)")
    ap.add_argument("--cpu-iters", type=int, default=40, help="Iterations per endpoint in cpu micro-profile")
    ap.add_argument("--ultra-dir", default="", help="Optional path to ultra/ tree to benchmark")
    ap.add_argument("--compare-ultra", default="", help="Base ultra/ dir for interleaved ABBA A/B run")
    ap.add_argument("--out", default="", help="Optional dir for screenshots")
    ap.add_argument("--json", default="", help="Optional path to write full JSON scoreboard")
    args = ap.parse_args()
    run_bench(args)


if __name__ == "__main__":
    main()
