"""Shared loopback-only benchmark harness helpers for ultra/ benches.

Used by both tools/bench_ultra.py (NFO) and tools/bench_ultra_scan.py (NOC).
Keeps site models, browser code, and trace analysis in their respective bench files.
"""
from __future__ import annotations

import hashlib
import io
import os
import pathlib
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent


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


def kill_recorded_pgrps(pids_file: pathlib.Path | None, extra_pids: list[int] | None = None) -> None:
    pgrps: set[int] = set()
    pids: set[int] = set()
    if pids_file is not None and pids_file.exists():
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


def make_synthetic_jpeg(
    w: int = 180,
    h: int = 220,
    seed: int = 0,
    quality: int = 88,
    skin_tone: bool = True,
    min_bytes: int = 0,
    detailed: bool = True,
) -> bytes:
    """Deterministic synthetic JPEG (no real creator imagery)."""
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (w, h))
    if skin_tone:
        px = []
        for y in range(h):
            for x in range(w):
                r = 210 + ((x + seed * 17) % 30) - (y // 15)
                g = 150 + ((y + seed * 13) % 25) - (x // 20)
                b = 110 + ((x ^ y ^ seed) % 20)
                if (x + seed * 11) % 37 < 4:
                    r, g, b = 45 + (seed * 7) % 30, 50, 65
                px.append((max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))))
        im.putdata(px)
    else:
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
            x1 = (seed * 37 + k * 73) % max(1, w - 40)
            y1 = (seed * 61 + k * 89) % max(1, h - 40)
            sz = 20 + ((seed + k * 19) % max(20, min(w, h) // 5))
            col = ((r0 + k * 29) % 255, (g0 + k * 41) % 255, (b0 + k * 53) % 255)
            dr.ellipse([x1, y1, x1 + sz, y1 + sz], fill=col)

    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality)
    data = buf.getvalue()
    if min_bytes and len(data) < min_bytes:
        data += b"\x00" * (min_bytes - len(data))
    return data


# ---------------------------------------------------------------------------
# Unified sitecustomize.py shim (hard loopback + connect_ex + UDP + DNS guard)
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
import urllib.parse
import urllib.request

_STUB_PORT = int(os.environ.get("ULTRA_STUB_PORT") or "0")
_EXAMPLE_STUB_PORT = int(os.environ.get("ULTRA_BENCH_STUB_PORT") or "0")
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


def _is_loopback_host(host):
    if host is None or host == "":
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    h = str(host).split(":")[0].lower().strip("[]")
    return h in ("127.0.0.1", "::1", "localhost")


def _check_addr(sock, address, op):
    if getattr(sock, "family", None) == getattr(socket, "AF_UNIX", -1):
        return
    if isinstance(address, tuple) and address:
        if not _is_loopback_host(address[0]):
            raise OSError(f"ULTRA_STUB blocked non-loopback {op} to {address[0]!r}")


_ORIG_CONNECT = socket.socket.connect
_ORIG_CONNECT_EX = socket.socket.connect_ex
_ORIG_SENDTO = socket.socket.sendto
_ORIG_GETADDRINFO = socket.getaddrinfo
_ORIG_GETHOSTBYNAME = socket.gethostbyname


def _guarded_connect(self, address):
    _check_addr(self, address, "connect")
    return _ORIG_CONNECT(self, address)


def _guarded_connect_ex(self, address):
    _check_addr(self, address, "connect_ex")
    return _ORIG_CONNECT_EX(self, address)


def _guarded_sendto(self, data, *args):
    if args:
        _check_addr(self, args[-1], "sendto")
    return _ORIG_SENDTO(self, data, *args)


def _guarded_getaddrinfo(host, port, *args, **kwargs):
    if _is_loopback_host(host):
        return _ORIG_GETADDRINFO(host, port, *args, **kwargs)
    if _EXAMPLE_STUB_PORT and isinstance(host, str) and host.strip().lower().endswith(".example"):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 80)))]
    raise socket.gaierror(socket.EAI_NONAME, f"ULTRA_STUB blocked non-loopback getaddrinfo for {host!r}")


def _guarded_gethostbyname(hostname):
    if _is_loopback_host(hostname):
        return _ORIG_GETHOSTBYNAME(hostname)
    raise socket.gaierror(socket.EAI_NONAME, f"ULTRA_STUB blocked non-loopback gethostbyname for {hostname!r}")


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
socket.socket.sendto = _guarded_sendto
socket.getaddrinfo = _guarded_getaddrinfo
socket.gethostbyname = _guarded_gethostbyname


if _STUB_PORT or _EXAMPLE_STUB_PORT:
    if os.environ.get("ULTRA_STUB_FORCE_STDLIB", "1") == "1":
        sys.modules["curl_cffi"] = None

    _OrigHTTP = http.client.HTTPConnection
    _OrigHTTPS = http.client.HTTPSConnection

    def _should_route(host):
        if _is_loopback_host(host):
            return 0
        if _STUB_PORT:
            return _STUB_PORT
        if _EXAMPLE_STUB_PORT and str(host or "").split(":")[0].lower().endswith(".example"):
            return _EXAMPLE_STUB_PORT
        return 0

    def _make_stub_conn(orig_cls, scheme):
        class _StubConn(_OrigHTTP):
            def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kwargs):
                self._stub_target_port = _should_route(host)
                self._stub_bypass = self._stub_target_port == 0
                self._stub_host = host
                self._stub_scheme = scheme
                if self._stub_bypass:
                    orig_cls.__init__(self, host, port=port, timeout=timeout, **kwargs)
                else:
                    _OrigHTTP.__init__(self, "127.0.0.1", self._stub_target_port, timeout=timeout)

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
                self.putheader("X-Bench-Host", self._stub_host)
                self.putheader("X-Stub-Scheme", self._stub_scheme)
                self.putheader("X-Stub-Step", _HTTP_STEP)
                self.putheader("X-Stub-Pid", str(os.getpid()))

        _StubConn.__name__ = orig_cls.__name__
        return _StubConn

    http.client.HTTPConnection = _make_stub_conn(_OrigHTTP, "http")
    http.client.HTTPSConnection = _make_stub_conn(_OrigHTTPS, "https")

if _EXAMPLE_STUB_PORT:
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


def write_sitecustomize(shim_dir: pathlib.Path, bin_dir: pathlib.Path | None = None) -> None:
    shim_dir.mkdir(parents=True, exist_ok=True)
    (shim_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_SRC, encoding="utf-8")
    if bin_dir is not None:
        install_failing_curl(bin_dir)


# ---------------------------------------------------------------------------
# Server start / stop
# ---------------------------------------------------------------------------
def start_ultra_server(
    ultra_dir: pathlib.Path,
    scan_enabled: bool = True,
    shim_dir: pathlib.Path | None = None,
    bin_dir: pathlib.Path | None = None,
    extra_env: dict[str, str] | None = None,
    capture_err: bool = True,
    start_new_session: bool = False,
    wait_steps: int = 150,
):
    port = free_port()
    path_val = os.environ.get("PATH", "/usr/bin:/bin")
    if bin_dir is not None:
        install_failing_curl(bin_dir)
        path_val = str(bin_dir) + os.pathsep + path_val

    tmp_dir = ultra_dir / ".bench_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": path_val,
        "HOME": str(ultra_dir),
        "TMPDIR": str(tmp_dir),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "SCAN_ENABLED": "1" if scan_enabled else "0",
        "INCOGNITON_DISABLE": "1",
    }
    if shim_dir is not None:
        existing_pp = os.environ.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(shim_dir) + (os.pathsep + existing_pp if existing_pp else "")
    if extra_env:
        env.update(extra_env)

    err_path = ultra_dir / "server.err"
    err_fh = open(err_path, "w") if capture_err else None
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open", "--port", str(port)],
        cwd=str(ultra_dir),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=err_fh if err_fh is not None else subprocess.DEVNULL,
        close_fds=True,
        start_new_session=start_new_session,
    )
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(wait_steps):
        if proc.poll() is not None:
            if err_fh is not None:
                err_fh.close()
            tail = err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
            raise RuntimeError(f"ultra exited early rc={proc.returncode}:\n{tail}")
        try:
            with urllib.request.urlopen(base_url + "/healthz", timeout=1) as r:
                if r.status == 200:
                    return proc, err_fh, err_path, base_url
        except OSError:
            time.sleep(0.05)
    stop_ultra_server(proc, err_fh)
    tail = err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
    raise RuntimeError(f"ultra did not become healthy:\n{tail}")


def stop_ultra_server(proc, err_fh=None, pids_file: pathlib.Path | None = None) -> None:
    if pids_file is not None:
        kill_recorded_pgrps(pids_file, [proc.pid] if proc is not None else None)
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
# Base HTTP/1.1 Keep-Alive Stub Server with active+completed request logging
# ---------------------------------------------------------------------------
class ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128


class BaseStubServer:
    """Loopback HTTP/1.1 keep-alive stub server with active & completed request logging.

    Subclasses override ``dispatch(host, scheme, path_q, t0)`` (returning
    ``(code, ctype, body_bytes, extra_headers_or_none)`` where ``code == -1`` drops
    the connection), and may optionally override ``before_dispatch`` / ``after_dispatch``.
    """

    def __init__(self, new_conn_delay: float = 0.0):
        self.new_conn_delay = new_conn_delay
        self.stop_event = threading.Event()
        self.log_lock = threading.Lock()
        self.requests: list[dict] = []
        self._active_reqs: dict[int, dict] = {}
        self._next_req_id = 0
        self.port = free_port()
        self._server = self._build_server()
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self._server.shutdown()
        self._server.server_close()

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

    def _finish_req(self, rid: int, t1: float, status: int, nbytes: int) -> None:
        with self.log_lock:
            entry = self._active_reqs.pop(rid, None)
            if entry is not None:
                entry["t1"] = t1
                entry["wait"] = round(t1 - entry["t0"], 4)
                entry["status"] = status
                entry["bytes"] = nbytes
                self.requests.append(entry)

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

    def before_dispatch(self, step: str, orig_host: str, path_q: str, t0: float):
        """Optional hook returning (entry_extras_dict, early_response_or_none, cleanup_token)."""
        return {}, None, None

    def after_dispatch(self, cleanup_token, code: int, extra: dict | None) -> None:
        pass

    def dispatch(self, host: str, scheme: str, path_q: str, t0: float):
        return 404, "text/plain", b"not found", None

    def _build_server(self):
        stub = self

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
                orig_host = (
                    self.headers.get("X-Stub-Host")
                    or self.headers.get("X-Bench-Host")
                    or self.headers.get("Host")
                    or ""
                ).split(":")[0].lower()
                orig_scheme = (self.headers.get("X-Stub-Scheme") or "https").lower()
                step = self.headers.get("X-Stub-Step") or "unknown"
                pid = int(self.headers.get("X-Stub-Pid") or "0")
                path_q = self.path
                orig_url = f"{orig_scheme}://{orig_host}{path_q}"

                extras, early, token = stub.before_dispatch(step, orig_host, path_q, t0)
                entry = {
                    "t0": t0, "t1": t0, "wait": 0.0,
                    "step": step, "pid": pid, "host": orig_host, "url": orig_url,
                    "status": 0, "bytes": 0, "reused": conn_reused, "hanging": False,
                }
                if extras:
                    entry.update(extras)
                rid = stub._begin_req(entry)

                code = 0
                extra_hdrs = None
                try:
                    if early is not None:
                        code, ctype, body, extra_hdrs = early
                        stub._finish_req(rid, time.monotonic(), code, len(body))
                        try:
                            self._send(code, body, ctype=ctype, extra=extra_hdrs)
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            self.close_connection = True
                        return

                    if not conn_reused and stub.new_conn_delay > 0:
                        if not stub._sleep(stub.new_conn_delay):
                            return

                    code, ctype, body, extra_hdrs = stub.dispatch(orig_host, orig_scheme, path_q, t0)
                    if code == -1:
                        self.close_connection = True
                        stub._finish_req(rid, time.monotonic(), 0, 0)
                        try:
                            self.connection.close()
                        except OSError:
                            pass
                        return

                    stub._finish_req(rid, time.monotonic(), code, len(body))
                    try:
                        self._send(code, body, ctype=ctype, extra=extra_hdrs)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        self.close_connection = True
                finally:
                    stub.after_dispatch(token, code, extra_hdrs)

        return ReuseThreadingHTTPServer(("127.0.0.1", self.port), Handler)


# ---------------------------------------------------------------------------
# Output fingerprint + diff
# ---------------------------------------------------------------------------
def output_fingerprint(
    state: dict,
    links_all: list[str],
    assets: dict | None = None,
    export_likely: list[str] | None = None,
    export_possible: list[str] | None = None,
    export_media: list[str] | None = None,
) -> dict:
    rep = state.get("report") or {}
    links_sorted = sorted(links_all)
    out = {
        "total": int(rep.get("total") or 0),
        "likely": int(rep.get("likely") or 0),
        "possible": int(rep.get("possible") or 0),
        "direct_media": int(rep.get("direct_media") or 0),
        "pages": int(rep.get("pages") or 0),
        "domains": sorted([d["domain"], d["n"]] for d in (rep.get("domains") or [])),
        "aliases": sorted(rep.get("aliases") or []),
        "cse_sites": sorted(s["domain"] for s in (rep.get("cse_sites") or [])),
        "scan_rc": (state.get("scan") or {}).get("rc"),
        "links_all_count": len(links_sorted),
        "links_all_sha": hashlib.sha256("\n".join(links_sorted).encode()).hexdigest()[:16],
        "links_all": links_sorted,
    }
    if assets is not None:
        out["gallery_count"] = len(assets.get("gallery") or [])
        out["gimages_count"] = len(assets.get("gimages") or [])
    if export_likely is not None:
        el = sorted(export_likely)
        out["export_likely_count"] = len(el)
        out["export_likely_sha"] = hashlib.sha256("\n".join(el).encode()).hexdigest()[:16]
        out["export_likely"] = el
    if export_possible is not None:
        ep = sorted(export_possible)
        out["export_possible_count"] = len(ep)
        out["export_possible_sha"] = hashlib.sha256("\n".join(ep).encode()).hexdigest()[:16]
        out["export_possible"] = ep
    if export_media is not None:
        em = sorted(export_media)
        out["export_media_count"] = len(em)
        out["export_media_sha"] = hashlib.sha256("\n".join(em).encode()).hexdigest()[:16]
        out["export_media"] = em
    return out


def diff_outputs(base_out: dict, pr_out: dict) -> list[str]:
    diffs: list[str] = []
    scalar_keys = (
        "total", "likely", "possible", "direct_media", "pages",
        "gallery_count", "gimages_count", "scan_rc", "links_count",
    )
    list_keys = (
        "export_likely", "export_possible", "export_media",
        "links_all", "links", "domains", "aliases", "cse_sites",
    )
    for k in scalar_keys:
        if k in base_out or k in pr_out:
            if base_out.get(k) != pr_out.get(k):
                diffs.append(f"{k}: base={base_out.get(k)} != pr={pr_out.get(k)}")
    for k in list_keys:
        if k in base_out or k in pr_out:
            bv, pv = base_out.get(k) or [], pr_out.get(k) or []
            if bv != pv:
                sb, sp = set(map(str, bv)), set(map(str, pv))
                diffs.append(f"{k}: base={len(bv)} pr={len(pv)} missing={len(sb - sp)} extra={len(sp - sb)}")
    return diffs
