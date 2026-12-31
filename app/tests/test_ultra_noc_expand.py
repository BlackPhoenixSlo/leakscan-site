"""Guards (NOC): --expand pass 2 does not download good posts twice, and still re-asks whatever failed in pass 1."""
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


def test_expand_pass2_reuses_good_posts_and_retries_failures(tmp_path):
    counts = Counter()
    lock = threading.Lock()
    started = threading.Event()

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
            # Domains D/E: refuse / answer empty until pass 2 has begun (first question about janedoxe), then fine
            if path == "/sitea/janedoxe/" or path.endswith("/janedoxe/"):
                started.set()
            if path in ("/sited/janedoee/", "/sitee/janedoee/"):
                if not started.is_set():
                    return self._send(503, "busy") if path.startswith("/sited") else self._send(200, "<html></html>")
                return self._send(
                    200,
                    f"<html><body><img src='https://cdn.example/janedoee-{path[5]}1.jpg'>" + " " * 350 + "</body></html>",
                )
            # Domain F: posts 3+ refused in pass 1
            m = path.startswith("/sitef/janedoee/") and path.rstrip("/").rsplit("/", 1)[-1]
            if m == "janedoee" or (m and m.isdigit() and int(m) <= 9):
                if m.isdigit() and int(m) > 2 and not started.is_set():
                    return self._send(403, "no")
                return self._send(
                    200,
                    f"<html><body><img src='https://cdn.example/janedoee-f{m}.jpg'>" + " " * 350 + "</body></html>",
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
        for x in "de":
            dmap[f"site{x}.test"] = {
                "method": "profile", "verified": True, "check_url": f"http://127.0.0.1:{port}/site{x}/{{name}}/",
            }
        dmap["sitef.test"] = dict(dmap["siteb.test"], **{
            k: dmap["siteb.test"][k].replace("/siteb/", "/sitef/") for k in ("check_url", "content_url")})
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
            f"lc.time.sleep = lambda s: None\n"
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
        assert data["sited.test"]["media"] == ["https://cdn.example/janedoee-d1.jpg"], "refused in pass 1, never retried"
        assert data["sitee.test"]["media"] == ["https://cdn.example/janedoee-e1.jpg"], "empty in pass 1, never retried"
        assert len(data["sitef.test"]["media"]) == 10, f"refused posts never retried: {data['sitef.test']['media']}"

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


def test_expand_pass2_second_chance_all_failure_modes(tmp_path, monkeypatch):
    mods = _load_ultra(("fetch_common", "leak_crawler"))
    fc, lc = mods["fetch_common"], mods["leak_crawler"]
    lc.BLOCKED_HOSTS.clear()
    lc.KNOWN_SLUGS.clear()
    lc._GOOD_POSTS.clear()

    def _page(slug, tag, n):
        imgs = "".join(f"<img src='https://cdn.example/{slug}/{tag}-{i}.jpg'>" for i in range(n))
        return f"<html><head><title>{slug}</title></head><body>{imgs}" + " " * 350 + "</body></html>"

    ch_html = "<html><head><title>Just a moment...</title></head><body>cf-browser-verification" + " " * 350 + "</body></html>"
    soft_html = "<html><head><title>One more step</title></head><body>" + "y" * 900 + "</body></html>"

    modes = [
        "timeout", "reset", "429", "503", "challenge403", "challenge503",
        "challenge200", "softblock", "404once", "empty200", "partial200", "budgetcut",
    ]
    dmap = {
        "leakgallery.com": {"method": "search", "verified": True, "check_url": "https://leakgallery.com/search/{name}"},
    }
    for m in modes:
        if m == "budgetcut":
            dmap[f"{m}.example"] = {
                "method": "profile", "verified": True,
                "check_url": f"https://{m}.example/{{name}}/",
                "content_url": f"https://{m}.example/{{name}}/{{idx}}/",
                "idx_type": "seq", "idx_max": 10,
            }
        else:
            dmap[f"{m}.example"] = {
                "method": "profile", "verified": True,
                "check_url": f"https://{m}.example/{{name}}/",
            }

    state = {"pass2": False, "budget_cut_triggered": False}
    post_hits = Counter()

    orig_run_pass_orig = lc.crawl_domain

    def fake_crawl_domain(domain, info, aliases, args):
        if "janedoxe" in aliases:
            state["pass2"] = True
        return orig_run_pass_orig(domain, info, aliases, args)

    def fake_adapter(domain, info, aliases, args):
        found = ["janedoee", "janedoxe"]
        media = [[f"https://cdn.example/{s}/lg-1.jpg", f"https://leakgallery.com/{s}/"] for s in found]
        return {
            "domain": domain, "method": "api", "slugs": found, "pages": [],
            "media": [m for m, _ in media], "media_pairs": media,
            "slug_detail": lc.build_slug_detail(found, media, []),
        }

    def fake_http_get(url, timeout=15, extra_headers=None, max_bytes=900000):
        pr = urllib.parse.urlsplit(url)
        host = pr.hostname or ""
        kind = host.split(".")[0]
        segs = [s for s in pr.path.split("/") if s]
        if pr.query or not segs or segs[0] != "janedoee":
            return 404, url, "<html>not found</html>"
        if kind == "budgetcut":
            if len(segs) == 1:
                return 200, url, _page("janedoee", "root", 2)
            idx = int(segs[1]) if segs[1].isdigit() else 99
            if idx <= 6:
                post_hits[idx] += 1
                if not state["pass2"] and idx > 2:
                    # Simulate budget/refusal cutting off posts 3..6 in pass 1
                    state["budget_cut_triggered"] = True
                    return 503, url, "busy"
                return 200, url, _page("janedoee", f"p{idx}", 2)
            return 404, url, "<html>not found</html>"
        if len(segs) != 1:
            return 404, url, "<html>not found</html>"
        if not state["pass2"]:
            if kind in ("timeout", "reset"):
                return 0, url, ""
            if kind == "429":
                return 429, url, "slow down"
            if kind == "503":
                return 503, url, "unavailable"
            if kind == "challenge403":
                return 403, url, ch_html
            if kind == "challenge503":
                return 503, url, ch_html
            if kind == "challenge200":
                return 200, url, ch_html
            if kind == "softblock":
                return 200, url, soft_html
            if kind == "404once":
                return 404, url, "<html>not found</html>"
            if kind == "empty200":
                return 200, url, "<html><body></body></html>"
            if kind == "partial200":
                return 200, url, _page("janedoee", kind, 3)
        return 200, url, _page("janedoee", kind, 10)

    monkeypatch.setattr(lc, "crawl_domain", fake_crawl_domain)
    monkeypatch.setitem(lc.ADAPTERS, "leakgallery.com", fake_adapter)
    monkeypatch.setattr(fc, "http_get", fake_http_get)
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)

    map_path = tmp_path / "m.json"
    map_path.write_text(json.dumps(dmap), encoding="utf-8")
    out_prefix = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [
        "leak_crawler.py", "janedoee", "--map", str(map_path),
        "--out", str(out_prefix), "--politeness", "0", "--max-pages", "1",
        "--workers", "4", "--no-slug-cache", "--expand",
    ])
    lc.main()

    recs = {r["domain"]: r for r in json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))}
    for m in modes:
        if m == "budgetcut":
            assert len(recs[f"{m}.example"]["media"]) == 14, f"budgetcut lost posts: {recs[f'{m}.example']['media']}"
            assert post_hits[1] == 1 and post_hits[2] == 1, f"good pass-1 posts fetched twice: {post_hits}"
        else:
            assert len(recs[f"{m}.example"]["media"]) == 10, f"{m} failed second-chance recovery: {recs[f'{m}.example']}"


