"""Guards (NOC): HTTP/1.1 keep-alive reuse, stale-socket recovery without consuming retries, framing/isolation safety, and C-speed skin scoring."""
import concurrent.futures
import gzip
import http.server
import importlib.util
import io
import json
import pathlib
import random
import socket
import sys
import threading
import time

from PIL import Image

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_ultra(names):
    saved_mods = {k: sys.modules.get(k) for k in names}
    saved_path = list(sys.path)
    loaded = {}
    try:
        sys.path.insert(0, str(ULTRA))
        for k in names:
            sys.modules.pop(k, None)
        for k in names:
            spec = importlib.util.spec_from_file_location(k, ULTRA / f"{k}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[k] = mod
            spec.loader.exec_module(mod)
            loaded[k] = mod
        return loaded
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


class _KeepAliveServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def test_fetch_common_reuses_http11_keepalive_and_recovers_stale_socket_without_consuming_retries(monkeypatch):
    mods = _load_ultra(("fetch_common", "netloc", "leak_crawler"))
    fc = mods["fetch_common"]
    lc = mods["leak_crawler"]
    monkeypatch.setattr(fc, "_curl", None)
    monkeypatch.setattr(lc, "MIN_INTERVAL", 0.0)
    for k in fc._PROXY_ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    fc.close_pool()

    accepted_ports = []
    drop_next = {"on": False}

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            accepted_ports.append(self.client_address[1])
            if drop_next["on"]:
                drop_next["on"] = False
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass
                return
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "/ok")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"hello keepalive " + self.path.encode()
            self.send_response(200 if self.path != "/nf" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _KeepAliveServer(("127.0.0.1", 0), H)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port}"
        st1, _, b1 = fc.http_get(f"{base}/a")
        st2, _, b2 = fc.http_get(f"{base}/b")
        st3, u3, b3 = fc.http_get(f"{base}/redir")
        st4, _, b4 = fc.http_get(f"{base}/nf")
        assert (st1, b1) == (200, "hello keepalive /a")
        assert (st2, b2) == (200, "hello keepalive /b")
        assert (st3, u3, b3) == (200, f"{base}/ok", "hello keepalive /ok")
        assert (st4, b4) == (404, "hello keepalive /nf")
        assert len(set(accepted_ports)) == 1, f"expected 1 TCP connection reused, got ports {accepted_ports}"

        # Stale keep-alive socket drop must succeed with leak_crawler.fetch(..., retries=0)
        # so zero caller retries are consumed when a reused socket is closed by the server.
        drop_next["on"] = True
        st5, _, b5 = lc.fetch(f"{base}/after-drop", timeout=5, retries=0)
        assert (st5, b5) == (200, "hello keepalive /after-drop")
        assert len(set(accepted_ports)) == 2
    finally:
        fc.close_pool()
        srv.shutdown()
        srv.server_close()


def test_keepalive_handles_framing_resets_chunked_gzip_and_cross_host_and_scan_isolation(monkeypatch):
    mods = _load_ultra(("fetch_common",))
    fc = mods["fetch_common"]
    monkeypatch.setattr(fc, "_curl", None)
    for k in fc._PROXY_ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    fc.close_pool()

    host1_reqs = []

    def _raw_server(sock, actions):
        idx = 0
        while idx < len(actions):
            try:
                conn, _ = sock.accept()
            except OSError:
                break
            conn.settimeout(3.0)
            try:
                while idx < len(actions):
                    data = conn.recv(4096)
                    if not data:
                        break
                    first_line = data.split(b"\r\n", 1)[0].decode("latin-1")
                    path = first_line.split(" ")[1]
                    host1_reqs.append((path, data.decode("latin-1")))
                    resp_bytes, close_after = actions[idx]
                    idx += 1
                    conn.sendall(resp_bytes)
                    if close_after:
                        break
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    host2_headers = []

    class H2(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            host2_headers.append({k.lower(): v for k, v in self.headers.items()})
            body = b"host2-clean-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv2 = _KeepAliveServer(("127.0.0.1", 0), H2)
    port2 = srv2.server_port
    threading.Thread(target=srv2.serve_forever, daemon=True).start()

    gz_body = gzip.compress(b"chunked-gzip-payload-ok")
    chunked_gz = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Encoding: gzip\r\nConnection: keep-alive\r\n\r\n"
        + f"{len(gz_body):x}\r\n".encode("ascii") + gz_body + b"\r\n0\r\n\r\n"
    )
    actions = [
        # 1) Normal response with Set-Cookie, then server closes idle connection cleanly
        (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nSet-Cookie: secret=leakme\r\nConnection: keep-alive\r\n\r\nok1", True),
        # 2) Idle-closed socket evicted before sending; no Cookie leaked; Keep-Alive: max=1 closes after reply
        (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: keep-alive\r\nKeep-Alive: timeout=5, max=1\r\n\r\nok2", False),
        # 3) Mid-response reset (Content-Length 5000, only 5 bytes sent, then socket closed)
        (b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\nConnection: keep-alive\r\n\r\nshort", True),
        # 4) Truncated chunked body (mid-chunk EOF)
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: keep-alive\r\n\r\n100\r\nhello", True),
        # 5) Missing Content-Length (read-to-EOF) — must read completely and NOT reuse closed socket
        (b"HTTP/1.1 200 OK\r\n\r\nno-content-length-body", True),
        # 6) Smaller Content-Length with trailing garbage left on wire — select() evicts before next req
        (b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: keep-alive\r\n\r\ngoodTRAILING_GARBAGE", False),
        # 7) Chunked + gzip body on a fresh clean socket (no desync from trailing garbage!)
        (chunked_gz, False),
        # 8) Cross-host redirect to srv2 (different origin/port)
        (f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{port2}/landed\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n".encode("ascii"), False),
    ]

    s1 = socket.socket()
    s1.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s1.bind(("127.0.0.1", 0))
    s1.listen(8)
    port1 = s1.getsockname()[1]
    t1 = threading.Thread(target=_raw_server, args=(s1, actions), daemon=True)
    t1.start()
    try:
        base1 = f"http://127.0.0.1:{port1}"

        assert fc.http_get(f"{base1}/one") == (200, f"{base1}/one", "ok1")
        time.sleep(0.05)

        assert fc.http_get(f"{base1}/two") == (200, f"{base1}/two", "ok2")
        assert "secret=leakme" not in host1_reqs[1][1]
        assert len(fc._conn_pool()) == 0, "Keep-Alive: max=1 must close socket immediately"

        assert fc.http_get(f"{base1}/midreset")[0] == 0
        assert fc.http_get(f"{base1}/truncchunk")[0] == 0
        assert fc.http_get(f"{base1}/nocl") == (200, f"{base1}/nocl", "no-content-length-body")

        assert fc.http_get(f"{base1}/wrongcl") == (200, f"{base1}/wrongcl", "good")
        time.sleep(0.02)

        assert fc.http_get(f"{base1}/chunkgz") == (200, f"{base1}/chunkgz", "chunked-gzip-payload-ok")

        st, fu, body = fc.http_get(
            f"{base1}/redir",
            extra_headers={"Authorization": "Bearer secret", "Cookie": "sid=1", "Referer": f"{base1}/p"},
        )
        assert (st, fu, body) == (200, f"http://127.0.0.1:{port2}/landed", "host2-clean-ok")
        assert len(host2_headers) == 1
        for leaked in ("authorization", "cookie", "referer", "origin"):
            assert leaked not in host2_headers[0], f"{leaked} leaked across redirect: {host2_headers[0]}"
        assert len(host1_reqs) == len(actions), f"unexpected extra requests: {len(host1_reqs)} vs {len(actions)}"

        # Cross-scan / worker-exit isolation: close_pool() empties pool and exiting worker threads
        # do not share sockets with a subsequent scan's worker threads.
        assert len(fc._conn_pool()) > 0
        fc.close_pool()
        assert len(fc._conn_pool()) == 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            ex.submit(fc.http_get, f"http://127.0.0.1:{port2}/scan1").result()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            st_s2, _, _ = ex.submit(fc.http_get, f"http://127.0.0.1:{port2}/scan2").result()
        assert st_s2 == 200
        assert "cookie" not in host2_headers[-1]
    finally:
        fc.close_pool()
        s1.close()
        srv2.shutdown()
        srv2.server_close()


def test_build_gallery_per_site_keepalive_and_bit_exact_skin_score(monkeypatch, tmp_path):
    mods = _load_ultra(("fetch_common", "netloc", "build_gallery"))
    fc = mods["fetch_common"]
    bg = mods["build_gallery"]
    monkeypatch.setattr(fc, "_curl", None)
    for k in fc._PROXY_ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    fc.close_pool()

    # 1) Bit-exact skin_score match against original per-pixel formula
    rng = random.Random(123)
    img_bytes = []
    for _ in range(4):
        im = Image.frombytes("RGB", (90, 90), bytes(rng.getrandbits(8) for _ in range(90 * 90 * 3)))
        buf = io.BytesIO()
        im.save(buf, "PNG")
        raw = buf.getvalue()
        img_bytes.append(raw)
        px = list(Image.open(io.BytesIO(raw)).convert("RGB").getdata())
        expected = sum(
            1 for r, g, b in px
            if r > 95 and g > 40 and b > 20 and (max(r, g, b) - min(r, g, b)) > 15
            and abs(r - g) > 15 and r > g and r > b
        ) / len(px)
        assert bg.skin_score(raw) == expected

    # 2) Per-site sequential keep-alive fetch in build_gallery keeps max_conc == 1 and reuses 1 socket
    ports = []
    in_flight = [0]
    max_conc = [0]
    lock = threading.Lock()

    class ImgH(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            with lock:
                ports.append(self.client_address[1])
                in_flight[0] += 1
                max_conc[0] = max(max_conc[0], in_flight[0])
            time.sleep(0.02)
            idx = int(self.path.rsplit("-", 1)[-1].split(".")[0]) % len(img_bytes)
            body = img_bytes[idx]
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            with lock:
                in_flight[0] -= 1

    srv = _KeepAliveServer(("127.0.0.1", 0), ImgH)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        crawl = [{
            "domain": "127.0.0.1",
            "media": [f"http://127.0.0.1:{port}/janedoee-{i}.png" for i in range(4)],
        }]
        cf = tmp_path / "crawl.json"
        cf.write_text(json.dumps(crawl), encoding="utf-8")
        out_txt = tmp_path / "gallery.txt"
        cache_dir = tmp_path / "cache"
        monkeypatch.setattr(sys, "argv", [
            "build_gallery.py", "--crawl", str(cf), "--strong", "janedoee",
            "--out", str(out_txt), "--cache", str(cache_dir),
        ])
        bg.main()
        assert len(ports) == 4
        assert max_conc[0] == 1, f"expected max_conc=1 per site, got {max_conc[0]}"
        assert len(set(ports)) == 1, f"expected 1 reused TCP connection, got {len(set(ports))}"
        assert out_txt.exists() and len(out_txt.read_text(encoding="utf-8").strip().splitlines()) == 1
    finally:
        fc.close_pool()
        srv.shutdown()
        srv.server_close()
