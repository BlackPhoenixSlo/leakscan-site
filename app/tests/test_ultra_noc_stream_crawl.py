"""Guards (NOC): streaming SITE_READY handoff from leak_scanner to leak_crawler without same-site overlap."""
import http.server
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


class _StubServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def test_leak_scanner_stream_ready_waits_for_all_mirrors_of_registrable_site(tmp_path):
    """SITE_READY for a registrable site must wait until ALL aliases and ALL mirror subdomains finish."""
    events = []
    ev_lk = threading.Lock()
    mirror_gate = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            host = (self.headers.get("Host") or "").split(":")[0]
            with ev_lk:
                events.append(("req_start", host, self.path))
            if "slow" in self.path:
                mirror_gate.wait(timeout=2.0)
            body = f"<html><head><title>janedoee</title></head><body>janedoee content {'x' * 400}</body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            with ev_lk:
                events.append(("req_end", host, self.path))

    srv = _StubServer(("127.0.0.1", 0), H)
    port = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        dmap = {
            "alpha.example": {
                "method": "profile",
                "check_url": f"http://127.0.0.1:{port}/alpha/{{name}}/",
                "verified": True,
            },
            "m.alpha.example": {
                "method": "profile",
                "check_url": f"http://127.0.0.1:{port}/m-alpha-slow/{{name}}/",
                "verified": True,
            },
            "beta.example": {
                "method": "profile",
                "check_url": f"http://127.0.0.1:{port}/beta/{{name}}/",
                "verified": True,
            },
        }
        map_path = tmp_path / "map.json"
        map_path.write_text(json.dumps(dmap), encoding="utf-8")
        out_prefix = tmp_path / "scan"

        proc = subprocess.Popen(
            [
                sys.executable, str(ULTRA / "leak_scanner.py"),
                "janedoee", "jane.doe",
                "--map", str(map_path),
                "--out", str(out_prefix),
                "--workers", "6",
                "--stream-ready",
                "--ready-extra", "alpha.example",
            ],
            stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            text=True,
        )
        ready_order = []
        alpha_ready_before_release = []

        def _reader():
            for ln in proc.stderr:
                s = ln.strip()
                if s.startswith("SITE_READY "):
                    parts = s.split()
                    dom = parts[1]
                    ready_order.append((dom, int(parts[2])))
                    if dom.endswith("alpha.example") and not mirror_gate.is_set():
                        alpha_ready_before_release.append(dom)

        rt = threading.Thread(target=_reader, daemon=True)
        rt.start()

        # Wait until beta.example finishes and emits SITE_READY while m.alpha.example is still blocked
        deadline = time.monotonic() + 5.0
        while not any(d == "beta.example" for d, _ in ready_order) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert any(d == "beta.example" for d, _ in ready_order), f"beta.example should stream early; got {ready_order}"
        assert not alpha_ready_before_release, (
            f"alpha.example emitted SITE_READY before mirror m.alpha.example finished: {alpha_ready_before_release}"
        )

        mirror_gate.set()
        assert proc.wait(timeout=10) == 0
        rt.join(timeout=5)

        doms = [d for d, _ in ready_order]
        counts = dict(ready_order)
        assert set(doms) == {"alpha.example", "m.alpha.example", "beta.example"}
        assert doms.index("beta.example") < doms.index("alpha.example")
        assert counts["beta.example"] == 2
        assert counts["alpha.example"] == 4  # 2 mirrors x 2 aliases
    finally:
        mirror_gate.set()
        srv.shutdown()
        srv.server_close()


def test_leak_crawler_domains_stdin_streams_and_applies_late_seed_slugs(tmp_path):
    """--domains-stdin crawls domains as lines arrive and re-crawls uncovered slugs injected via SEED."""
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/sitea/janedoee/":
                body = (
                    "<html><head><title>janedoee</title></head><body>"
                    "<img src='http://sitea.example/img/janedoee-1.jpg'>" + " " * 350 + "</body></html>"
                ).encode()
                self.send_response(200)
            elif self.path == "/sitea/janedoee-seed/":
                body = (
                    "<html><head><title>janedoee-seed</title></head><body>"
                    "<img src='http://sitea.example/img/janedoee-seed-2.jpg'>" + " " * 350 + "</body></html>"
                ).encode()
                self.send_response(200)
            else:
                body = b"<html><title>404</title></html>"
                self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _StubServer(("127.0.0.1", 0), H)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        dmap = {
            "sitea.example": {
                "method": "profile",
                "check_url": f"http://127.0.0.1:{port}/sitea/{{name}}/",
                "verified": True,
            },
        }
        map_path = tmp_path / "map.json"
        map_path.write_text(json.dumps(dmap), encoding="utf-8")
        seed_path = tmp_path / "seed.json"
        seed_path.write_text(json.dumps({"sitea.example": ["janedoee-seed"]}), encoding="utf-8")
        out_prefix = tmp_path / "crawl"

        proc = subprocess.Popen(
            [
                sys.executable, str(ULTRA / "leak_crawler.py"),
                "janedoee",
                "--map", str(map_path),
                "--out", str(out_prefix),
                "--no-slug-cache",
                "--politeness", "0.0",
                "--max-pages", "1",
                "--domains-stdin",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc.stdin.write("DOMAIN sitea.example\n")
        proc.stdin.flush()

        # Wait for sitea.example to checkpoint its initial pass BEFORE SEED arrives
        deadline = time.monotonic() + 5.0
        while not (tmp_path / "crawl.json").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "crawl.json").exists(), "streaming crawler did not checkpoint before EOF"

        # Now inject SEED after sitea.example already finished pass 1
        proc.stdin.write(f"SEED {seed_path}\n")
        proc.stdin.flush()
        proc.stdin.close()

        rc = proc.wait(timeout=15)
        err = proc.stderr.read()
        assert rc == 0, err

        res = json.loads((tmp_path / "crawl.json").read_text(encoding="utf-8"))
        assert len(res) == 1
        media = set(res[0]["media"])
        assert "http://sitea.example/img/janedoee-1.jpg" in media
        assert "http://sitea.example/img/janedoee-seed-2.jpg" in media
    finally:
        srv.shutdown()
        srv.server_close()


def test_pipeline_steps_emits_stream_ready_and_domains_stdin_flags():
    """pipeline_steps wires --stream-ready (with MAJOR_SITES) and --domains-stdin cleanly."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("pipeline_steps", ULTRA / "pipeline_steps.py")
    ps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ps)

    scan_step = next(s for s in ps.STEPS if s["id"] == "scan")
    crawl_step = next(s for s in ps.STEPS if s["id"] == "crawl")

    ctx = {
        "name": "janedoee", "brand": "janedoee", "slug": "janedoee", "prefix": "webscans/t",
        "aliases_file": "aliases.txt", "alias_csv": "janedoee", "strong": "janedoee",
        "domains": "", "fast": False, "password": "", "web": False,
        "resume_crawl": False, "partial_crawl": False, "stream_ready": True, "domains_stdin": True,
        "live_chat": False, "google_shots": "cse", "solve": False, "solve_wait": 10, "only": "scan",
        "_scan_hits": True,
    }
    scan_cmd = scan_step["cmd"](ctx)
    assert "--stream-ready" in scan_cmd
    assert "--ready-extra" in scan_cmd
    extra_idx = scan_cmd.index("--ready-extra")
    assert "thefappening.plus" in scan_cmd[extra_idx + 1]

    crawl_cmd = crawl_step["cmd"](ctx)
    assert "--domains-stdin" in crawl_cmd
    assert "--domains" not in crawl_cmd


def test_pass2_schedules_slowest_pass1_domains_first_and_early_checkpoint_is_monotonic(tmp_path):
    """_domain_prio orders pass 2 by pass-1 duration desc, and on_first_media checkpoints before domain finish."""
    import importlib.util

    saved_path = list(sys.path)
    try:
        sys.path.insert(0, str(ULTRA))
        spec = importlib.util.spec_from_file_location("leak_crawler", ULTRA / "leak_crawler.py")
        lc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lc)
    finally:
        sys.path[:] = saved_path

    dur_hint = {"a-fast.example": 2.0, "z-slow.example": 45.0, "m-mid.example": 18.0}
    ordered = sorted(dur_hint.keys(), key=lambda d: lc._domain_prio(d, {}, {}, dur_hint=dur_hint))
    assert ordered == ["z-slow.example", "m-mid.example", "a-fast.example"]

    # Prove early checkpoint appears BEFORE a slow sequential post finishes and never shrinks afterward
    post_gate = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/search/janedoee/":
                body = (
                    "<html><head><title>janedoee</title></head><body>"
                    "<a href='/janedoee/'>janedoee</a>" + " " * 350 + "</body></html>"
                ).encode()
                self.send_response(200)
            elif self.path == "/janedoee/":
                body = (
                    "<html><head><title>janedoee</title></head><body>"
                    "<img src='http://seq.example/img/janedoee-grid-1.jpg'>" + " " * 350 + "</body></html>"
                ).encode()
                self.send_response(200)
            elif self.path == "/janedoee/1/":
                post_gate.wait(timeout=3.0)
                body = (
                    "<html><head><title>janedoee 1</title></head><body>"
                    "<img src='http://seq.example/img/janedoee-post-1.jpg'>" + " " * 350 + "</body></html>"
                ).encode()
                self.send_response(200)
            else:
                body = b"<html><title>404</title></html>"
                self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _StubServer(("127.0.0.1", 0), H)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        dmap = {
            "seq.example": {
                "method": "search",
                "check_url": f"http://127.0.0.1:{port}/search/{{name}}/",
                "content_url": f"http://127.0.0.1:{port}/{{name}}/{{idx}}/",
                "idx_type": "seq",
                "verified": True,
            },
        }
        map_path = tmp_path / "map.json"
        map_path.write_text(json.dumps(dmap), encoding="utf-8")
        out_prefix = tmp_path / "crawl"

        proc = subprocess.Popen(
            [
                sys.executable, str(ULTRA / "leak_crawler.py"),
                "janedoee",
                "--map", str(map_path),
                "--out", str(out_prefix),
                "--no-slug-cache",
                "--politeness", "0.0",
                "--max-pages", "1",
                "--item-depth", "2",
                "--domains-stdin",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc.stdin.write("DOMAIN seq.example\n")
        proc.stdin.flush()
        proc.stdin.close()

        # Early checkpoint MUST exist while post /1/ is still blocked!
        deadline = time.monotonic() + 3.0
        while not (tmp_path / "crawl.json").exists() and time.monotonic() < deadline:
            time.sleep(0.03)
        assert (tmp_path / "crawl.json").exists(), "early first-media checkpoint did not flush before post finished"
        early = json.loads((tmp_path / "crawl.json").read_text(encoding="utf-8"))
        assert len(early[0]["media"]) == 1

        post_gate.set()
        assert proc.wait(timeout=10) == 0, proc.stderr.read()
        final = json.loads((tmp_path / "crawl.json").read_text(encoding="utf-8"))
        assert len(final[0]["media"]) == 2
    finally:
        post_gate.set()
        srv.shutdown()
        srv.server_close()


def test_domains_stdin_enforces_prior_scan_cooldown_before_first_crawl_request(tmp_path):
    """DOMAIN <dom> <n_prior> reserves n_prior * politeness before the first crawl request."""
    first_req_t = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            first_req_t.append(time.monotonic())
            body = b"<html><title>404</title></html>"
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _StubServer(("127.0.0.1", 0), H)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        dmap = {
            "cool.example": {
                "method": "profile",
                "check_url": f"http://127.0.0.1:{port}/cool/{{name}}/",
                "verified": True,
            },
        }
        map_path = tmp_path / "map.json"
        map_path.write_text(json.dumps(dmap), encoding="utf-8")
        out_prefix = tmp_path / "crawl"

        proc = subprocess.Popen(
            [
                sys.executable, str(ULTRA / "leak_crawler.py"),
                "janedoee",
                "--map", str(map_path),
                "--out", str(out_prefix),
                "--no-slug-cache",
                "--politeness", "0.2",
                "--max-pages", "1",
                "--domains-stdin",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        t_send = time.monotonic()
        proc.stdin.write("DOMAIN cool.example 0.6\n")
        proc.stdin.flush()
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0, proc.stderr.read()
        assert first_req_t, "no crawl request sent"
        gap = first_req_t[0] - t_send
        assert gap >= 0.55, f"expected >= 0.6s cooldown, got {gap:.3f}s"
    finally:
        srv.shutdown()
        srv.server_close()


