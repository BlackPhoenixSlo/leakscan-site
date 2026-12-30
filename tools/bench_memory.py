#!/usr/bin/env python3
"""Repeatable browser memory, image decode, media, and compositor benchmark (NMP).

Starts tools/scan_stub.py on 127.0.0.1 and drives headless Chromium via Playwright with
--host-resolver-rules blocking every non-loopback host (Google Ads hard rule).

Screens measured:
  - empty          blank loopback HTML page (baseline browser overhead)
  - home_8s        / at load + 8 s
  - home_scroll    / scrolled slowly to the bottom and back
  - home_scan      / with an inline scan's report card painted (many thumbnails)
  - stored_report  /scan/?r=demoHuge0001
  - expanded_video / with the mini player expanded to 720p

Viewports:
  - phone-3x       390x844 @ DPR 3 (mobile + touch)
  - desktop-1x     1440x900 @ DPR 1
  - desktop-2x     1440x900 @ DPR 2

Per screen x viewport records:
  - renderer + GPU process RSS in MB (median and worst of N runs, plus delta over empty)
  - decoded image pixels vs rendered physical pixels (naturalWidth*naturalHeight vs CSS*DPR)
  - videos / GIFs / CSS animations still decoding or running while off-screen or tab hidden
  - compositor layer count and reasons for big layers (>= 50,000 px)

Note: headless desktop Chromium is not a real phone (no iOS/Android GPU tile budget,
no OS memory pressure killer); treat RSS and pixel/layer counts as a repeatable proxy.

Usage (on jaka):
  cd ~/leakscan-tmp/nmp && nice -n 10 uv run --with playwright python tools/bench_memory.py --runs 5
"""
import argparse
import asyncio
import json
import os
import pathlib
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time

from playwright.async_api import async_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent

VIEWPORTS = {
    "phone-3x": {
        "viewport": {"width": 390, "height": 844},
        "device_scale_factor": 3,
        "is_mobile": True,
        "has_touch": True,
    },
    "desktop-1x": {
        "viewport": {"width": 1440, "height": 900},
        "device_scale_factor": 1,
    },
    "desktop-2x": {
        "viewport": {"width": 1440, "height": 900},
        "device_scale_factor": 2,
    },
}

SCREENS = (
    "empty",
    "home_8s",
    "home_scroll",
    "home_scan",
    "stored_report",
    "expanded_video",
)

HOST_RULES = "MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost"

AUDIT_JS = """() => {
  const dpr = window.devicePixelRatio || 1;
  const vw = window.innerWidth, vh = window.innerHeight;
  const images = [];
  const videos = [];
  const animations = [];

  function walk(doc, frameRect, prefix) {
    if (!doc || !doc.documentElement) return;
    const win = doc.defaultView;
    const toTop = (r) => {
      if (!frameRect) return r;
      return {
        left: frameRect.left + r.left,
        top: frameRect.top + r.top,
        right: frameRect.left + r.right,
        bottom: frameRect.top + r.bottom,
        width: r.width,
        height: r.height,
      };
    };
    const isVisibleInTop = (el, r) => {
      if (!r || r.width <= 0 || r.height <= 0) return false;
      const cs = win.getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
      if (frameRect && (frameRect.width <= 0 || frameRect.height <= 0)) return false;
      const tr = toTop(r);
      return tr.right > 0 && tr.left < vw && tr.bottom > 0 && tr.top < vh;
    };

    for (const img of doc.querySelectorAll('img')) {
      if (!img.complete || !img.naturalWidth || !img.naturalHeight) continue;
      const src = img.currentSrc || img.getAttribute('src') || '';
      if (/\\.svg(\\?|$)/i.test(src) || src.startsWith('data:image/svg+xml')) continue;
      const r = img.getBoundingClientRect();
      const cs = win.getComputedStyle(img);
      const hidden = r.width <= 0 || r.height <= 0 || cs.display === 'none' || cs.visibility === 'hidden';
      const decodedPx = img.naturalWidth * img.naturalHeight;
      const renderedPx = hidden ? 0 : (r.width * dpr * r.height * dpr);
      const ratio = renderedPx > 0 ? +(decodedPx / renderedPx).toFixed(2) : null;
      const shortSrc = src.startsWith('data:') ? src.slice(0, 32) + '...' : src.replace(/^https?:\\/\\/[^/]+/, '');
      const isGif = /\\.gif(\\?|$)/i.test(src) || src.startsWith('data:image/gif');
      images.push({
        frame: prefix,
        src: shortSrc,
        natW: img.naturalWidth,
        natH: img.naturalHeight,
        cssW: Math.round(r.width),
        cssH: Math.round(r.height),
        decodedPx,
        renderedPx: Math.round(renderedPx),
        ratio,
        hidden,
        onScreen: !hidden && isVisibleInTop(img, r),
        isGif,
        cls: (img.className || '').toString().slice(0, 40),
      });
    }

    for (const v of doc.querySelectorAll('video')) {
      const r = v.getBoundingClientRect();
      const onScreen = isVisibleInTop(v, r);
      const src = (v.currentSrc || '').replace(/^https?:\\/\\/[^/]+/, '');
      videos.push({
        frame: prefix,
        src,
        cls: (v.className || '').toString().slice(0, 40),
        paused: v.paused,
        ended: v.ended,
        readyState: v.readyState,
        t: +v.currentTime.toFixed(2),
        vw: v.videoWidth,
        vh: v.videoHeight,
        onScreen,
        decodingOffscreen: !v.paused && !v.ended && v.readyState >= 2 && !onScreen,
      });
    }

    if (doc.getAnimations) {
      for (const a of doc.getAnimations()) {
        if (a.playState !== 'running') continue;
        const target = a.effect && a.effect.target;
        if (!target || !target.getBoundingClientRect) continue;
        const r = target.getBoundingClientRect();
        const onScreen = isVisibleInTop(target, r);
        const timing = a.effect.getComputedTiming ? a.effect.getComputedTiming() : {};
        const infinite = timing.iterations === Infinity;
        animations.push({
          frame: prefix,
          name: a.animationName || a.transitionProperty || 'web-anim',
          target: (target.tagName || '').toLowerCase() + (target.className ? '.' + String(target.className).trim().split(/\\s+/).slice(0, 2).join('.') : ''),
          infinite,
          onScreen,
          offscreenRunning: !onScreen,
        });
      }
    }

    for (const fr of doc.querySelectorAll('iframe')) {
      const frRect = fr.getBoundingClientRect();
      const cs = win.getComputedStyle(fr);
      const visRect = (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0)
        ? { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }
        : toTop(frRect);
      try {
        if (fr.contentDocument) {
          const name = (fr.getAttribute('src') || fr.className || 'iframe').slice(0, 32);
          walk(fr.contentDocument, visRect, prefix ? prefix + '>' + name : name);
        }
      } catch (e) {}
    }
  }

  walk(document, null, 'top');
  return {
    dpr,
    vw,
    vh,
    visibilityState: document.visibilityState,
    images,
    videos,
    animations,
  };
}"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_realistic_thumb_dir():
    """Create a temp --thumb-dir for scan_stub.py mapping stub-huge URLs to 240x240 WebPs
    (realistic Google encrypted-tbn0.gstatic.com size, instead of 1400x2100 showcase photos)."""
    pool = sorted((ROOT / "site" / "img" / "removals").glob("*.webp"))
    if not pool:
        return None
    td = pathlib.Path(tempfile.mkdtemp(prefix="bench_thumbs_"))
    index = {}
    for i, src_file in enumerate(pool):
        shutil.copyfile(src_file, td / f"t{i}.bin")
    urls = (
        [f"https://encrypted-tbn0.gstatic.com/images?q=tbn:DEMO{j + 1:04d}huge" for j in range(80)]
        + [f"https://encrypted-tbn0.gstatic.com/images?q=tbn:DEMO{200 + j:04d}huge" for j in range(30)]
    )
    for k, u in enumerate(urls):
        index[u] = {"file": f"t{k % len(pool)}", "type": "image/webp"}
    (td / "index.json").write_text(json.dumps(index))
    return td


def start_stub(port, thumb_dir=None):
    cmd = [sys.executable, str(ROOT / "tools" / "scan_stub.py"), "--port", str(port), "--delay", "0.02"]
    if thumb_dir:
        cmd += ["--thumb-dir", str(thumb_dir)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    line = proc.stdout.readline().decode("utf-8", "replace")
    if "scan stub on" not in line:
        proc.kill()
        raise RuntimeError(f"scan_stub failed to start: {line!r}")
    return proc


def read_proc_rss_mb(pid):
    """Read VmRSS in MB from /proc/<pid>/status (Linux) or ps (macOS)."""
    status_path = f"/proc/{pid}/status"
    if os.path.exists(status_path):
        try:
            with open(status_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024.0
        except OSError:
            return 0.0
        return 0.0
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True, stderr=subprocess.DEVNULL)
        return int(out.strip()) / 1024.0 if out.strip() else 0.0
    except Exception:
        return 0.0


async def measure_rss(browser):
    """Return {renderer_mb, gpu_mb, total_mb, browser_mb, procs} for this browser instance."""
    cdp = await browser.new_browser_cdp_session()
    try:
        info = await cdp.send("SystemInfo.getProcessInfo")
    finally:
        await cdp.detach()
    renderer_mb = 0.0
    gpu_mb = 0.0
    browser_mb = 0.0
    procs = []
    for p in info.get("processInfo", []):
        pid = int(p["id"])
        ptype = p.get("type", "")
        rss = read_proc_rss_mb(pid)
        procs.append({"pid": pid, "type": ptype, "rss_mb": round(rss, 2)})
        pt = ptype.lower()
        if pt == "renderer":
            renderer_mb += rss
        elif "gpu" in pt:
            gpu_mb += rss
        elif pt == "browser":
            browser_mb += rss
    return {
        "renderer_mb": round(renderer_mb, 2),
        "gpu_mb": round(gpu_mb, 2),
        "total_mb": round(renderer_mb + gpu_mb, 2),
        "browser_mb": round(browser_mb, 2),
        "n_renderer": sum(1 for x in procs if x["type"] == "renderer"),
    }


async def collect_layers(ctx, page):
    """Collect compositor layer count and reasons for big layers via CDP LayerTree."""
    cdp = await ctx.new_cdp_session(page)
    layers_box = []
    got = asyncio.Event()

    def on_layers(ev):
        layers_box.clear()
        layers_box.extend(ev.get("layers") or [])
        got.set()

    cdp.on("LayerTree.layerTreeDidChange", on_layers)
    try:
        await cdp.send("DOM.enable")
        await cdp.send("DOM.getDocument", {"depth": 1})
        await cdp.send("LayerTree.enable")
        # Nudge a repaint/frame so LayerTree emits if it hasn't yet.
        await page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        try:
            await asyncio.wait_for(got.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass

        layers = list(layers_box)
        drawing = [l for l in layers if l.get("drawsContent")]
        est_mb = sum(l.get("width", 0) * l.get("height", 0) * 4 for l in drawing) / (1024 * 1024)

        big = []
        for l in sorted(drawing, key=lambda x: x.get("width", 0) * x.get("height", 0), reverse=True):
            area = l.get("width", 0) * l.get("height", 0)
            if area < 50000 and len(big) >= 5:
                break
            if len(big) >= 12:
                break
            reasons = []
            try:
                cr = await cdp.send("LayerTree.compositingReasons", {"layerId": l["layerId"]})
                reasons = cr.get("compositingReasonIds") or cr.get("compositingReasons") or []
            except Exception:
                pass
            node_desc = ""
            bid = l.get("backendNodeId")
            if bid:
                try:
                    dn = await cdp.send("DOM.describeNode", {"backendNodeId": bid})
                    node = dn.get("node") or {}
                    tag = (node.get("localName") or node.get("nodeName") or "").lower()
                    attrs = node.get("attributes") or []
                    attr_map = {attrs[i]: attrs[i + 1] for i in range(0, len(attrs) - 1, 2)}
                    nid = f"#{attr_map['id']}" if attr_map.get("id") else ""
                    cls = "." + ".".join(attr_map["class"].split()[:2]) if attr_map.get("class") else ""
                    node_desc = f"{tag}{nid}{cls}"
                except Exception:
                    pass
            big.append({
                "node": node_desc or f"backend:{bid}",
                "w": round(l.get("width", 0)),
                "h": round(l.get("height", 0)),
                "est_mb": round(area * 4 / (1024 * 1024), 2),
                "reasons": reasons,
            })
        return {
            "total_layers": len(layers),
            "drawing_layers": len(drawing),
            "est_layer_mb": round(est_mb, 2),
            "big_layers": big,
        }
    finally:
        try:
            await cdp.send("LayerTree.disable")
        except Exception:
            pass
        await cdp.detach()


async def collect_hidden_audit(ctx, page):
    """Simulate a hidden tab (headless Chrome keeps visibilityState='visible' on bring_to_front)
    by toggling document.hidden/visibilityState + dispatching visibilitychange, then audit media/anims."""
    try:
        await page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
            Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        await asyncio.sleep(0.35)
        snap = await page.evaluate(AUDIT_JS)
        playing_videos = [v for v in snap["videos"] if not v["paused"] and not v["ended"] and v["readyState"] >= 2]
        running_anims = [a for a in snap["animations"] if a["infinite"]]
        return {
            "visibilityState": snap["visibilityState"],
            "hidden_playing_videos": len(playing_videos),
            "hidden_playing_video_list": playing_videos,
            "hidden_infinite_anims": len(running_anims),
            "hidden_infinite_anim_list": running_anims,
        }
    finally:
        await page.evaluate("""() => {
            delete document.hidden;
            delete document.visibilityState;
            document.dispatchEvent(new Event('visibilitychange'));
        }""")


async def launch_browser(pw):
    args = [
        f"--host-resolver-rules={HOST_RULES}",
        "--autoplay-policy=no-user-gesture-required",
        "--disable-background-networking",
    ]
    try:
        return await pw.chromium.launch(headless=True, args=args)
    except Exception:
        return await pw.chromium.launch(channel="chrome", headless=True, args=args)


async def run_screen_once(pw, base_url, vp_name, screen, detailed=False):
    vp_opts = VIEWPORTS[vp_name]
    browser = await launch_browser(pw)
    try:
        ctx = await browser.new_context(**vp_opts)
        page = await ctx.new_page()

        if screen == "empty":
            await page.route("**/__bench_empty", lambda r: r.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<!doctype html><html><head><meta charset=utf-8></head><body></body></html>",
            ))
            await page.goto(f"{base_url}/__bench_empty", wait_until="load", timeout=15000)
            await asyncio.sleep(0.3)
            rss = await measure_rss(browser)
            out = {"rss": rss}
            if detailed:
                out["audit"] = await page.evaluate(AUDIT_JS)
                out["layers"] = await collect_layers(ctx, page)
            return out

        if screen in ("home_8s", "home_scroll"):
            await page.goto(f"{base_url}/", wait_until="load", timeout=30000)
            await asyncio.sleep(8.0)
            rss_8s = await measure_rss(browser)
            res_8s = {"rss": rss_8s}
            if detailed:
                res_8s["audit"] = await page.evaluate(AUDIT_JS)
                res_8s["layers"] = await collect_layers(ctx, page)
                res_8s["hidden"] = await collect_hidden_audit(ctx, page)

            if screen == "home_8s":
                return res_8s

            # Scroll slowly to the bottom and back.
            total_h = await page.evaluate("() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)")
            vh = vp_opts["viewport"]["height"]
            step = max(250, int(vh * 0.7))
            for y in range(0, total_h + step, step):
                await page.evaluate(f"window.scrollTo(0, {y})")
                await asyncio.sleep(0.08)
            await asyncio.sleep(0.4)
            for y in range(total_h, -step, -step):
                await page.evaluate(f"window.scrollTo(0, {max(0, y)})")
                await asyncio.sleep(0.06)
            await asyncio.sleep(0.5)
            rss_sc = await measure_rss(browser)
            res_sc = {"rss": rss_sc}
            if detailed:
                res_sc["audit"] = await page.evaluate(AUDIT_JS)
                res_sc["layers"] = await collect_layers(ctx, page)
                res_sc["hidden"] = await collect_hidden_audit(ctx, page)
            return {"home_8s": res_8s, "home_scroll": res_sc}

        if screen == "home_scan":
            await page.goto(f"{base_url}/", wait_until="load", timeout=30000)
            await page.fill("#scan input[name='h'], #scan input[type='text']", "stub-huge")
            await page.click("#scan button[type='submit']")
            await page.wait_for_selector(".hero .report-card .live-strip img, .hero .report-card .live-rows li", timeout=20000)
            await asyncio.sleep(1.5)
            rss = await measure_rss(browser)
            out = {"rss": rss}
            if detailed:
                out["audit"] = await page.evaluate(AUDIT_JS)
                out["layers"] = await collect_layers(ctx, page)
                out["hidden"] = await collect_hidden_audit(ctx, page)
            return out

        if screen == "stored_report":
            await page.goto(f"{base_url}/scan/?r=demoHuge0001", wait_until="load", timeout=30000)
            await page.wait_for_selector(".g-img img, .g-strip img, .sites-list li", timeout=20000)
            await asyncio.sleep(1.5)
            rss = await measure_rss(browser)
            out = {"rss": rss}
            if detailed:
                out["audit"] = await page.evaluate(AUDIT_JS)
                out["layers"] = await collect_layers(ctx, page)
                out["hidden"] = await collect_hidden_audit(ctx, page)
            return out

        if screen == "expanded_video":
            await page.goto(f"{base_url}/", wait_until="load", timeout=30000)
            await page.wait_for_selector(".pip.on .pip-exp", timeout=15000)
            await asyncio.sleep(0.8)
            await page.click(".pip .pip-exp")
            await page.wait_for_selector(".pip.big", timeout=10000)
            # Wait for 720p layer to load and play
            await asyncio.sleep(2.5)
            rss = await measure_rss(browser)
            out = {"rss": rss}
            if detailed:
                out["audit"] = await page.evaluate(AUDIT_JS)
                out["layers"] = await collect_layers(ctx, page)
                out["hidden"] = await collect_hidden_audit(ctx, page)
            return out

        raise ValueError(f"Unknown screen: {screen}")
    finally:
        await browser.close()


def summarize_audit(audit, hidden):
    if not audit:
        return {}
    imgs = audit.get("images", [])
    oversized = [i for i in imgs if i["ratio"] is not None and i["ratio"] > 2.0]
    oversized.sort(key=lambda x: x["decodedPx"], reverse=True)
    hidden_decoded = [i for i in imgs if i["hidden"] and i["decodedPx"] > 0]
    total_decoded_mpx = round(sum(i["decodedPx"] for i in imgs) / 1e6, 2)
    offscreen_videos = [v for v in audit.get("videos", []) if v["decodingOffscreen"]]
    offscreen_gifs = [i for i in imgs if i["isGif"] and not i["onScreen"]]
    offscreen_anims = [a for a in audit.get("animations", []) if a["offscreenRunning"] and a["infinite"]]
    return {
        "n_images": len(imgs),
        "decoded_mpx": total_decoded_mpx,
        "oversized_2x_count": len(oversized),
        "oversized_top": oversized[:8],
        "hidden_decoded_count": len(hidden_decoded),
        "offscreen_videos": len(offscreen_videos),
        "offscreen_video_list": offscreen_videos,
        "offscreen_gifs": len(offscreen_gifs),
        "offscreen_infinite_anims": len(offscreen_anims),
        "offscreen_anim_list": offscreen_anims,
        "hidden_playing_videos": (hidden or {}).get("hidden_playing_videos", 0),
        "hidden_infinite_anims": (hidden or {}).get("hidden_infinite_anims", 0),
        "hidden_video_list": (hidden or {}).get("hidden_playing_video_list", []),
        "hidden_anim_list": (hidden or {}).get("hidden_infinite_anim_list", []),
    }


async def run_all(args):
    port = free_port()
    thumb_dir = build_realistic_thumb_dir()
    stub = start_stub(port, thumb_dir=thumb_dir)
    base_url = f"http://127.0.0.1:{port}"
    t0 = time.monotonic()
    try:
        vps = args.viewports or list(VIEWPORTS.keys())
        screens = args.screens or list(SCREENS)
        # Group home_8s + home_scroll into a single browser run when both are requested.
        plan = []
        for vp in vps:
            if "home_8s" in screens and "home_scroll" in screens:
                plan.append((vp, "home_scroll_pair"))
                rest = [s for s in screens if s not in ("home_8s", "home_scroll")]
            else:
                rest = list(screens)
            for s in rest:
                plan.append((vp, s))

        # raw[(vp, screen)] = list of run dicts
        raw = {(vp, s): [] for vp in vps for s in screens}
        sem = asyncio.Semaphore(args.workers)

        async with async_playwright() as pw:
            async def job(vp, kind, run_idx):
                detailed = (run_idx == 0)
                async with sem:
                    t_s = time.monotonic()
                    if kind == "home_scroll_pair":
                        res = await run_screen_once(pw, base_url, vp, "home_scroll", detailed=detailed)
                        raw[(vp, "home_8s")].append(res["home_8s"])
                        raw[(vp, "home_scroll")].append(res["home_scroll"])
                        print(f"[run {run_idx + 1}/{args.runs}] {vp} home_8s+scroll ({time.monotonic() - t_s:.1f}s)", file=sys.stderr, flush=True)
                    else:
                        res = await run_screen_once(pw, base_url, vp, kind, detailed=detailed)
                        if kind == "home_scroll":
                            raw[(vp, "home_scroll")].append(res["home_scroll"])
                        else:
                            raw[(vp, kind)].append(res)
                        print(f"[run {run_idx + 1}/{args.runs}] {vp} {kind} ({time.monotonic() - t_s:.1f}s)", file=sys.stderr, flush=True)

            tasks = [
                job(vp, kind, i)
                for i in range(args.runs)
                for vp, kind in plan
            ]
            await asyncio.gather(*tasks)

        elapsed = round(time.monotonic() - t0, 1)
        summary = {"elapsed_s": elapsed, "runs": args.runs, "workers": args.workers, "viewports": {}}
        for vp in vps:
            empty_runs = raw.get((vp, "empty"), [])
            empty_med = statistics.median(r["rss"]["total_mb"] for r in empty_runs) if empty_runs else 0.0
            vp_out = {"empty_median_mb": round(empty_med, 2), "screens": {}}
            for s in screens:
                runs = raw[(vp, s)]
                if not runs:
                    continue
                totals = [r["rss"]["total_mb"] for r in runs]
                rends = [r["rss"]["renderer_mb"] for r in runs]
                gpus = [r["rss"]["gpu_mb"] for r in runs]
                med_total = round(statistics.median(totals), 2)
                worst_total = round(max(totals), 2)
                ours_med = round(max(0.0, med_total - empty_med), 2) if s != "empty" else 0.0
                ours_worst = round(max(0.0, worst_total - empty_med), 2) if s != "empty" else 0.0
                det = next((r for r in runs if "audit" in r), {})
                vp_out["screens"][s] = {
                    "median_mb": med_total,
                    "worst_mb": worst_total,
                    "renderer_med_mb": round(statistics.median(rends), 2),
                    "gpu_med_mb": round(statistics.median(gpus), 2),
                    "ours_median_mb": ours_med,
                    "ours_worst_mb": ours_worst,
                    "all_mb": totals,
                    "audit": summarize_audit(det.get("audit"), det.get("hidden")),
                    "layers": det.get("layers") or {},
                }
            summary["viewports"][vp] = vp_out
        return summary
    finally:
        stub.terminate()
        try:
            stub.wait(timeout=3)
        except subprocess.TimeoutExpired:
            stub.kill()
        if thumb_dir and thumb_dir.exists():
            shutil.rmtree(thumb_dir, ignore_errors=True)


def print_report(summary):
    print(f"## Browser Memory Benchmark ({summary['runs']} runs, {summary['workers']} workers, {summary['elapsed_s']}s)")
    print("Note: headless desktop Chromium on Linux is not a real phone; RSS and pixel/layer counts are a repeatable proxy.\n")
    for vp, vp_data in summary["viewports"].items():
        print(f"### {vp} (empty page baseline: {vp_data['empty_median_mb']:.1f} MB)")
        print("| Screen | Total med (MB) | Worst (MB) | Rend / GPU | Ours med (MB) | >2x imgs | Off-scr vid/anim | Hidden vid/anim | Layers (draw/tot) |")
        print("| --- | ---: | ---: | --- | ---: | ---: | --- | --- | --- |")
        for s, d in vp_data["screens"].items():
            a = d["audit"]
            ly = d["layers"]
            ov = a.get("oversized_2x_count", 0)
            off = f"{a.get('offscreen_videos', 0)}/{a.get('offscreen_infinite_anims', 0)}"
            hid = f"{a.get('hidden_playing_videos', 0)}/{a.get('hidden_infinite_anims', 0)}"
            lstr = f"{ly.get('drawing_layers', 0)}/{ly.get('total_layers', 0)} ({ly.get('est_layer_mb', 0):.1f}MB)"
            print(
                f"| `{s}` | {d['median_mb']:.1f} | {d['worst_mb']:.1f} | "
                f"{d['renderer_med_mb']:.1f} / {d['gpu_med_mb']:.1f} | **{d['ours_median_mb']:.1f}** | "
                f"{ov} | {off} | {hid} | {lstr} |"
            )
        print()
        # Show top oversized images, offscreen/hidden media, and big layers for non-empty screens
        for s, d in vp_data["screens"].items():
            if s == "empty":
                continue
            a = d["audit"]
            ly = d["layers"]
            ov_list = a.get("oversized_top") or []
            if ov_list:
                print(f"  - `{s}` oversized >2x images ({a['oversized_2x_count']} total):")
                for im in ov_list[:5]:
                    print(f"    - {im['src']} ({im['frame']}): nat {im['natW']}x{im['natH']} vs css {im['cssW']}x{im['cssH']} -> {im['ratio']}x")
            if a.get("offscreen_video_list"):
                print(f"  - `{s}` off-screen playing videos: {[(v['frame'], v['src']) for v in a['offscreen_video_list']]}")
            if a.get("hidden_video_list"):
                print(f"  - `{s}` tab-hidden playing videos: {[(v['frame'], v['src']) for v in a['hidden_video_list']]}")
            if a.get("offscreen_anim_list"):
                print(f"  - `{s}` off-screen infinite anims: {[(x['frame'], x['target'], x['name']) for x in a['offscreen_anim_list']]}")
            if a.get("hidden_anim_list"):
                print(f"  - `{s}` tab-hidden infinite anims: {[(x['frame'], x['target'], x['name']) for x in a['hidden_anim_list']]}")
            big = [b for b in (ly.get("big_layers") or []) if b["est_mb"] >= 0.5]
            if big:
                print(f"  - `{s}` big layers (>=0.5MB est):")
                for b in big[:5]:
                    print(f"    - {b['node']} {b['w']}x{b['h']} (~{b['est_mb']}MB): {', '.join(b['reasons'])}")
        print()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=5, help="Runs per screen x viewport (default: 5)")
    ap.add_argument("--workers", type=int, default=1, help="Max concurrent Chromium instances (default: 1)")
    ap.add_argument("--viewport", dest="viewports", action="append", choices=list(VIEWPORTS.keys()))
    ap.add_argument("--screen", dest="screens", action="append", choices=list(SCREENS))
    ap.add_argument("--json", default="", help="Write raw JSON summary to path")
    args = ap.parse_args()
    summary = asyncio.run(run_all(args))
    print_report(summary)
    if args.json:
        out = pathlib.Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
