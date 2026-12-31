"""Guards (NOC): --expand pass 2 crawls only new identities without re-crawling pass-1 aliases."""
import importlib.util
import json
import pathlib
import subprocess
import sys
import threading
import urllib.parse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
ULTRA = ROOT / "ultra"


def test_expand_pass2_only_crawls_new_ids_and_merges_onto_pass1(tmp_path):
    counts = Counter()
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            host = (self.headers.get("Host") or "").split(":")[0].lower()
            path = urllib.parse.urlsplit(self.path).path
            with lock:
                counts[(host, path)] += 1

            # Domain A (search): reveals new identity `janedoxe` alongside `janedoee`
            if path == "/search/janedoee":
                body = (
                    "<html><body>"
                    "<a href='http://127.0.0.1:" + str(port) + "/sitea/janedoee/'>janedoee</a>"
                    "<a href='http://127.0.0.1:" + str(port) + "/sitea/janedoxe/'>janedoxe</a>"
                    + " " * 350 + "</body></html>"
                )
                return self._send(200, body)
            if path == "/sitea/janedoee/":
                return self._send(
                    200,
                    "<html><body><img src='https://cdn.example/janedoee-a1.jpg'>" + " " * 350 + "</body></html>",
                )
            if path == "/sitea/janedoxe/":
                return self._send(
                    200,
                    "<html><body><img src='https://cdn.example/janedoxe-a1.jpg'>" + " " * 350 + "</body></html>",
                )
            # Domain B (profile + seq): hosts janedoee posts 1..3; does NOT host janedoxe
            if path == "/siteb/janedoee/":
                return self._send(
                    200,
                    "<html><body><img src='https://cdn.example/janedoee-b0.jpg'>" + " " * 350 + "</body></html>",
                )
            if path in ("/siteb/janedoee/1/", "/siteb/janedoee/2/", "/siteb/janedoee/3/"):
                idx = path.rstrip("/").rsplit("/", 1)[-1]
                return self._send(
                    200,
                    f"<html><body><img src='https://cdn.example/janedoee-b{idx}.jpg'>" + " " * 350 + "</body></html>",
                )
            # Domain C (profile): hosts BOTH janedoee (pass 1) AND janedoxe (pass 2)
            if path == "/sitec/janedoee/":
                return self._send(
                    200,
                    "<html><body><img src='https://cdn.example/janedoee-c1.jpg'>" + " " * 350 + "</body></html>",
                )
            if path == "/sitec/janedoxe/":
                return self._send(
                    200,
                    "<html><body><img src='https://cdn.example/janedoxe-c1.jpg'>" + " " * 350 + "</body></html>",
                )
            return self._send(404, "<html>not found</html>")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        dmap = {
            "sitea.test": {
                "method": "search",
                "verified": True,
                "check_url": f"http://127.0.0.1:{port}/search/{{name}}",
                "content_url": f"http://127.0.0.1:{port}/sitea/{{name}}/{{idx}}/",
                "idx_type": "id",
            },
            "siteb.test": {
                "method": "profile",
                "verified": True,
                "check_url": f"http://127.0.0.1:{port}/siteb/{{name}}/",
                "content_url": f"http://127.0.0.1:{port}/siteb/{{name}}/{{idx}}/",
                "idx_type": "seq",
                "idx_max": 10,
            },
            "sitec.test": {
                "method": "profile",
                "verified": True,
                "check_url": f"http://127.0.0.1:{port}/sitec/{{name}}/",
            },
        }
        map_path = tmp_path / "map.json"
        map_path.write_text(json.dumps(dmap), encoding="utf-8")
        out_prefix = tmp_path / "out"
        driver = tmp_path / "run.py"
        driver.write_text(
            f"import sys\n"
            f"sys.path.insert(0, {str(ULTRA)!r})\n"
            f"import leak_crawler as lc\n"
            f"def _fake_adapter(domain, info, aliases, args, skip_slugs=None):\n"
            f"    skip_slugs = set(skip_slugs or ())\n"
            f"    found = [s for s in ('janedoee', 'janedoxe') if s not in skip_slugs]\n"
            f"    media = [[f'https://cdn.example/{{s}}-a1.jpg', f'http://127.0.0.1:{port}/sitea/{{s}}/'] for s in found]\n"
            f"    return {{'domain': domain, 'method': 'api', 'slugs': found, 'pages': [],\n"
            f"            'media': [m for m, _ in media], 'media_pairs': media,\n"
            f"            'slug_detail': lc.build_slug_detail(found, media, [])}}\n"
            f"lc.ADAPTERS['sitea.test'] = _fake_adapter\n"
            f"sys.argv = ['leak_crawler.py', 'janedoee', '--map', {str(map_path)!r},\n"
            f"            '--out', {str(out_prefix)!r}, '--politeness', '0', '--max-pages', '1',\n"
            f"            '--no-slug-cache', '--expand']\n"
            f"lc.main()\n",
            encoding="utf-8",
        )
        r = subprocess.run([sys.executable, str(driver)], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, f"crawler failed: {r.stderr}"

        data = {rec["domain"]: rec for rec in json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))}
        assert set(data["siteb.test"]["media"]) == {
            "https://cdn.example/janedoee-b0.jpg",
            "https://cdn.example/janedoee-b1.jpg",
            "https://cdn.example/janedoee-b2.jpg",
            "https://cdn.example/janedoee-b3.jpg",
        }
        assert set(data["sitec.test"]["media"]) == {
            "https://cdn.example/janedoee-c1.jpg",
            "https://cdn.example/janedoxe-c1.jpg",
        }
        assert set(data["sitec.test"]["slugs"]) == {"janedoee", "janedoxe"}

        for idx in (1, 2, 3):
            hits = sum(v for (_, p), v in counts.items() if p == f"/siteb/janedoee/{idx}/")
            assert hits == 1, f"siteb janedoee post {idx} fetched {hits} times (expected 1)"
        sitec_p1_hits = sum(v for (_, p), v in counts.items() if p == "/sitec/janedoee/")
        assert sitec_p1_hits <= 2, f"sitec janedoee fetched {sitec_p1_hits} times (pass 2 re-crawled it)"

        # --resume pass 1 must STILL re-crawl carried shallow domains at full depth
        seed_shallow = [{
            "domain": "siteb.test", "method": "profile", "slugs": ["janedoee"],
            "pages": [], "media": ["https://cdn.example/janedoee-b0.jpg"],
            "media_pairs": [["https://cdn.example/janedoee-b0.jpg", f"http://127.0.0.1:{port}/siteb/janedoee/"]],
            "slug_detail": [], "blocked": "",
        }]
        resume_prefix = tmp_path / "res"
        (tmp_path / "res.json").write_text(json.dumps(seed_shallow), encoding="utf-8")
        r2 = subprocess.run(
            [sys.executable, str(ULTRA / "leak_crawler.py"), "janedoee", "--map", str(map_path),
             "--domains", "siteb.test", "--out", str(resume_prefix), "--politeness", "0",
             "--max-pages", "1", "--no-slug-cache", "--resume"],
            capture_output=True, text=True, timeout=15,
        )
        assert r2.returncode == 0, f"resume failed: {r2.stderr}"
        res_data = {rec["domain"]: rec for rec in json.loads((tmp_path / "res.json").read_text(encoding="utf-8"))}
        assert "https://cdn.example/janedoee-b3.jpg" in res_data["siteb.test"]["media"]
    finally:
        srv.shutdown()
        srv.server_close()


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


def test_discover_slugs_pass1_preserves_unmatched_known_slugs(monkeypatch):
    lc = _load_ultra(("fetch_common", "leak_crawler"))["leak_crawler"]

    monkeypatch.setattr(lc, "KNOWN_SLUGS", {"example.test": ["altseed", "janedoee"]})
    monkeypatch.setattr(lc, "fetch", lambda url, timeout=15, retries=2, hdrs=None: (404, url, ""))
    info = {"method": "profile", "check_url": "https://example.test/{name}/"}

    p1 = lc.discover_slugs("example.test", info, ["janedoee"], timeout=2)
    assert "altseed" in p1 and "janedoee" in p1

    p2 = lc.discover_slugs("example.test", info, ["janedoxe"], timeout=2, skip_slugs={"altseed", "janedoee"})
    assert "altseed" not in p2 and "janedoee" not in p2

