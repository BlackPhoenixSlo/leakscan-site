#!/usr/bin/env python3
"""Measure real wire bytes for landing pages (phone + desktop, cold cache, at load and load + 8 s).

Usage:
  uv run --with playwright python tools/measure_bytes.py [--base URL] [--wait 8] [--workers 4] [--json OUT.json]

Without --base, starts a local stdlib server backed by app/site_static.py (same headers and compression as prod).
Uses Chromium CDP Network events (responseReceived + dataReceived + loadingFinished) to record
bytes the browser has consumed; in-flight video may be under-counted at both `load` and `load + 8 s`.
"""
import argparse
import asyncio
import http.server
import json
import os
import pathlib
import socketserver
import sys
import threading
import time
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent

DEFAULT_PAGES = [
    "/",
    "/pro/",
    "/scan/",
    "/faq/how-dmca-takedown-works.html",
    "/removals/leaked-onlyfans-fansly-content.html",
]

VIEWPORTS = {
    "phone": dict(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True),
    "desktop": dict(viewport={"width": 1440, "height": 900}, device_scale_factor=1),
}


def start_local_server():
    sys.path.insert(0, str(ROOT / "app"))
    import site_static

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            path = urlsplit(self.path).path
            if not site_static.serve(self, path):
                self.send_error(404)

        def do_HEAD(self):
            self.do_GET()

        def log_message(self, fmt, *args):
            pass

    class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = ThreadedServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def _short_key(url, base_origin):
    sp = urlsplit(url)
    origin = f"{sp.scheme}://{sp.netloc}"
    if origin == base_origin:
        return sp.path + (f"?{sp.query}" if sp.query else ""), True
    return f"{sp.netloc}{sp.path}", False


GOOGLE_HOSTS = (
    "googletagmanager.com",
    "google-analytics.com",
    "googlesyndication.com",
    "googleadservices.com",
    "doubleclick.net",
    "google.com",
)
VIDEO_EXTS = (".webm", ".mp4")


def _is_google_host(host):
    h = (host or "").lower().split(":", 1)[0]
    return any(h == g or h.endswith("." + g) for g in GOOGLE_HOSTS)


def _is_video_path(key):
    return urlsplit(key).path.lower().endswith(VIDEO_EXTS)


def _snapshot(reqs, base_origin):
    files = {}
    first_total = 0
    third_total = 0
    video_total = 0
    for r in reqs.values():
        url = r.get("url") or ""
        if not url.startswith(("http://", "https://")):
            continue
        wire = r["finished_bytes"] if r["finished"] else (r["header_bytes"] + r["data_bytes"])
        key, is_first = _short_key(url, base_origin)
        entry = files.setdefault(key, {"bytes": 0, "first_party": is_first, "reqs": 0, "encoding": r.get("encoding", "")})
        entry["bytes"] += wire
        entry["reqs"] += 1
        if r.get("encoding") and not entry["encoding"]:
            entry["encoding"] = r["encoding"]
        if is_first:
            first_total += wire
        else:
            third_total += wire
        if _is_video_path(key):
            video_total += wire
    total = first_total + third_total
    return {
        "total": total,
        "first_party": first_total,
        "third_party": third_total,
        "non_video": total - video_total,
        "files": files,
    }


async def measure_one(browser, base_url, path, vp_name, vp_opts, wait_s, sem, block_google=False):
    sp_base = urlsplit(base_url)
    base_origin = f"{sp_base.scheme}://{sp_base.netloc}"
    url = base_origin + path
    async with sem:
        ctx = await browser.new_context(**vp_opts)
        if block_google:
            async def _abort_google(route):
                if _is_google_host(urlsplit(route.request.url).netloc):
                    await route.abort()
                else:
                    await route.continue_()
            await ctx.route("**/*", _abort_google)
        page = await ctx.new_page()
        cdp = await ctx.new_cdp_session(page)
        await cdp.send("Network.enable")

        reqs = {}

        def on_req(ev):
            rid = ev["requestId"]
            reqs.setdefault(rid, {
                "url": ev["request"]["url"],
                "header_bytes": 0,
                "data_bytes": 0,
                "finished_bytes": 0,
                "finished": False,
                "encoding": "",
            })

        def on_resp(ev):
            rid = ev["requestId"]
            resp = ev["response"]
            r = reqs.setdefault(rid, {
                "url": resp["url"],
                "header_bytes": 0,
                "data_bytes": 0,
                "finished_bytes": 0,
                "finished": False,
                "encoding": "",
            })
            r["url"] = resp["url"]
            r["header_bytes"] += int(resp.get("encodedDataLength") or 0)
            hdrs = {k.lower(): v for k, v in (resp.get("headers") or {}).items()}
            if hdrs.get("content-encoding"):
                r["encoding"] = hdrs["content-encoding"]

        def on_data(ev):
            rid = ev["requestId"]
            if rid in reqs:
                reqs[rid]["data_bytes"] += int(ev.get("encodedDataLength") or 0)

        def on_fin(ev):
            rid = ev["requestId"]
            if rid in reqs:
                reqs[rid]["finished"] = True
                reqs[rid]["finished_bytes"] = int(ev.get("encodedDataLength") or 0)

        cdp.on("Network.requestWillBeSent", on_req)
        cdp.on("Network.responseReceived", on_resp)
        cdp.on("Network.dataReceived", on_data)
        cdp.on("Network.loadingFinished", on_fin)

        # Attach to sub-frame targets (e.g. mini player iframe of /video/) too.
        await cdp.send("Target.setAutoAttach", {
            "autoAttach": True,
            "waitForDebuggerOnStart": False,
            "flatten": True,
        })

        t0 = time.monotonic()
        await page.goto(url, wait_until="load", timeout=30000)
        load_ms = round((time.monotonic() - t0) * 1000)
        at_load = _snapshot(reqs, base_origin)

        await page.wait_for_timeout(int(wait_s * 1000))
        at_wait = _snapshot(reqs, base_origin)

        await ctx.close()
        return {
            "page": path,
            "viewport": vp_name,
            "load_ms": load_ms,
            "at_load": at_load,
            "at_wait": at_wait,
        }


def kb(n):
    return f"{n / 1024:,.1f}"


def print_report(results, wait_s):
    print(f"## Wire bytes summary (KB; cold cache; load and load + {wait_s:g} s)\n")
    print(f"| Page | Viewport | load (ms) | load KB | 1st / 3rd | load+{wait_s:g}s KB | non-video KB | 1st / 3rd |")
    print("| --- | --- | ---: | ---: | --- | ---: | ---: | --- |")
    for r in results:
        l, w = r["at_load"], r["at_wait"]
        print(
            f"| `{r['page']}` | {r['viewport']} | {r['load_ms']} | {kb(l['total'])} | "
            f"{kb(l['first_party'])} / {kb(l['third_party'])} | "
            f"**{kb(w['total'])}** | {kb(w['non_video'])} | {kb(w['first_party'])} / {kb(w['third_party'])} |"
        )

    for vp in ("phone", "desktop"):
        home = next((r for r in results if r["page"] == "/" and r["viewport"] == vp), None)
        if not home:
            continue
        w = home["at_wait"]
        print(
            f"\n### Scoreboard: `/` ({vp}, load + {wait_s:g} s) — "
            f"total {kb(w['total'])} KB (non-video {kb(w['non_video'])} KB)\n"
        )
        print("| File | Party | Encoding | Reqs | Wire KB | Share |")
        print("| --- | --- | --- | ---: | ---: | ---: |")
        total = max(1, home["at_wait"]["total"])
        rows = sorted(home["at_wait"]["files"].items(), key=lambda kv: kv[1]["bytes"], reverse=True)
        for path, info in rows:
            party = "1st" if info["first_party"] else "3rd"
            enc = info["encoding"] or "none"
            share = info["bytes"] * 100.0 / total
            print(f"| `{path}` | {party} | {enc} | {info['reqs']} | {kb(info['bytes'])} | {share:.1f}% |")


async def run(args):
    srv = None
    base_url = args.base
    local = not base_url or urlsplit(base_url).hostname in ("127.0.0.1", "localhost")
    if not base_url:
        srv, base_url = start_local_server()
    try:
        t0 = time.monotonic()
        sem = asyncio.Semaphore(args.workers)
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch()
            except Exception:
                browser = await p.chromium.launch(channel="chrome")
            tasks = [
                measure_one(browser, base_url, path, vp_name, vp_opts, args.wait, sem, block_google=local)
                for path in args.pages
                for vp_name, vp_opts in VIEWPORTS.items()
            ]
            results = await asyncio.gather(*tasks)
            await browser.close()
        elapsed = time.monotonic() - t0
        print_report(results, args.wait)
        print(f"\nMeasured {len(results)} loads against {base_url} in {elapsed:.1f} s.")
        if args.json:
            out = pathlib.Path(args.json)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"base": base_url, "wait_s": args.wait, "results": results}, indent=2))
    finally:
        if srv:
            srv.shutdown()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="", help="Base URL to measure (default: local app/site_static.py server)")
    ap.add_argument("--wait", type=float, default=8.0, help="Seconds after load to measure (default: 8)")
    ap.add_argument("--workers", type=int, default=4, help="Max concurrent pages (default: 4)")
    ap.add_argument("--json", default="", help="Write full JSON breakdown to path")
    ap.add_argument("pages", nargs="*", default=DEFAULT_PAGES, help="Page paths to measure")
    args = ap.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
