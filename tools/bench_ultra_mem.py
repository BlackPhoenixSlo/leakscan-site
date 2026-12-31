#!/usr/bin/env python3
"""Repeatable renderer/GPU memory, image, animation, layer & thumbnail benchmark for ultra/ (NMP).

Reuses tools/ultra_bench_common.py, tools/bench_ultra.py, tools/bench_ultra_bytes.py,
and tools/bench_ultra_rt.py. Loopback-only (127.0.0.1), synthetic fixtures only, no .env.

Measures on desktop_2x (1440x900 @2x) and phone_2x (390x844 @2x, 4x CPU + Fast 4G):
  - whale:         finished whale report (/s/whaleRep0001) at top, mid, bottom, scrolled-back, hidden
  - scan_500:      stubbed live scan streaming >=500 wall images (mid-scan, settled, scrolled, hidden)
  - server_thumbs: server CPU ms/thumb, RAM delta, Pillow/stub call counts on cold, warm,
                   8-way concurrent, post-restart, and failed/replaced source checks
  - failures:      0 / 50 / 80 / 100 % failing /media images on whale open (req count, peak req/s, parity)

Usage (on jaka, inside suite-slot):
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_mem.py --runs 1
  nice -n 10 /home/jaka/.venvs/discord-bot/bin/python tools/bench_ultra_mem.py --compare-ultra base-ultra --runs 2
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import pathlib
import shutil
import signal
import statistics
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_TOOLS_DIR = str(pathlib.Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from ultra_bench_common import (
    ROOT,
    SITECUSTOMIZE_SRC,
    copy_ultra_tree,
    free_port,
    make_synthetic_jpeg,
    start_ultra_server as _start_ultra_server_common,
    stop_ultra_server as stop_proc,
    write_sitecustomize,
)
from bench_ultra import (
    FAST4G,
    ULTRA_SRC,
    populate_demo_and_whale,
    read_loadavg,
    start_stub_server,
    write_stub_detection_map,
)
from bench_ultra_bytes import WireMeterProxy
from bench_ultra_rt import SYNTH_PIPELINE_SRC, _proc_cpu_ms

VIEWPORTS_2X = (
    ("desktop_2x", {"width": 1440, "height": 900}, 2, False),
    ("phone_2x", {"width": 390, "height": 844}, 2, True),
)

# ---------------------------------------------------------------------------
# Server-side thumbnail instrumentation shim (bench temp dir only)
# ---------------------------------------------------------------------------
MEM_SHIM_EXTRA = r'''
_MEM_STATS_PATH = os.environ.get("ULTRA_MEM_STATS_PATH") or ""
if _MEM_STATS_PATH:
    import builtins as _bi
    import signal as _sig
    import threading as _th

    _m_lock = _th.Lock()
    _m_counts = {
        "pil_open_calls": 0,
        "pil_save_calls": 0,
        "asset_bytes_calls": 0,
        "fetch_remote_thumb_calls": 0,
        "thumb_from_bytes_calls": 0,
    }

    def _m_inc(k, n=1):
        with _m_lock:
            _m_counts[k] = _m_counts.get(k, 0) + n

    def _m_dump(*_a):
        try:
            with _m_lock:
                snap = dict(_m_counts)
            tmp = _MEM_STATS_PATH + f".tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(snap, fh)
            os.replace(tmp, _MEM_STATS_PATH)
        except Exception:
            pass

    if hasattr(_sig, "SIGUSR1"):
        try:
            _sig.signal(_sig.SIGUSR1, _m_dump)
        except Exception:
            pass
    atexit.register(_m_dump)

    def _m_patch_pil(pil_img_mod):
        if getattr(pil_img_mod, "_nmp_hooked", False):
            return
        pil_img_mod._nmp_hooked = True
        orig_open = pil_img_mod.open
        orig_save = pil_img_mod.Image.save

        def wrapped_open(*a, **kw):
            _m_inc("pil_open_calls")
            return orig_open(*a, **kw)

        def wrapped_save(self, *a, **kw):
            _m_inc("pil_save_calls")
            return orig_save(self, *a, **kw)

        pil_img_mod.open = wrapped_open
        pil_img_mod.Image.save = wrapped_save

    def _m_patch_lss(mod):
        if getattr(mod, "_nmp_hooked", False):
            return
        mod._nmp_hooked = True
        if getattr(mod, "_PILImage", None) is not None:
            _m_patch_pil(mod._PILImage)
        for fn_name, key in (
            ("asset_bytes", "asset_bytes_calls"),
            ("fetch_remote_thumb", "fetch_remote_thumb_calls"),
            ("_thumb_from_bytes", "thumb_from_bytes_calls"),
        ):
            fn = getattr(mod, fn_name, None)
            if fn is not None:
                def _mk(f, k):
                    def _w(*a, **kw):
                        _m_inc(k)
                        return f(*a, **kw)
                    return _w
                setattr(mod, fn_name, _mk(fn, key))

    _m_orig_imp = _bi.__import__

    def _m_imp(name, globals=None, locals=None, fromlist=(), level=0):
        mod = _m_orig_imp(name, globals, locals, fromlist, level)
        if name == "live_stream_site":
            _m_patch_lss(mod)
        elif name == "PIL.Image":
            _m_patch_pil(mod)
        return mod

    _bi.__import__ = _m_imp

    if os.path.basename(sys.argv[0] if sys.argv else "") == "live_stream_site.py":
        def _hook_main():
            for _ in range(300):
                m = sys.modules.get("__main__")
                if m is not None and hasattr(m, "main") and hasattr(m, "asset_bytes"):
                    _m_patch_lss(m)
                    return
                time.sleep(0.01)
        _th.Thread(target=_hook_main, daemon=True).start()
'''


def write_mem_sitecustomize(shim_dir: pathlib.Path, bin_dir: pathlib.Path | None = None) -> None:
    write_sitecustomize(shim_dir, bin_dir=bin_dir)
    p = shim_dir / "sitecustomize.py"
    p.write_text(p.read_text(encoding="utf-8") + "\n" + MEM_SHIM_EXTRA, encoding="utf-8")


def _read_mem_stats(pid: int, stats_path: pathlib.Path) -> dict:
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


def _diff_dict(a: dict, b: dict) -> dict:
    return {k: int(b.get(k, 0)) - int(a.get(k, 0)) for k in sorted(set(a) | set(b))}


def _proc_rss_hwm_mb(pid: int) -> tuple[float, float]:
    rss_kb = hwm_kb = 0
    try:
        for ln in pathlib.Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if ln.startswith("VmRSS:"):
                rss_kb = int(ln.split()[1])
            elif ln.startswith("VmHWM:"):
                hwm_kb = int(ln.split()[1])
    except Exception:
        pass
    return round(rss_kb / 1024.0, 2), round(hwm_kb / 1024.0, 2)


def _chromium_proc_mem(root_pid: int) -> dict:
    """Measure RSS & PSS of all Chromium child processes spawned under root_pid."""
    children: dict[int, list[int]] = {}
    for p in pathlib.Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            st = (p / "stat").read_text(encoding="utf-8", errors="replace")
            rest = st.rsplit(")", 1)[1].split()
            ppid = int(rest[1])
            children.setdefault(ppid, []).append(int(p.name))
        except Exception:
            pass

    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(children.get(pid, []))

    by_kind = {
        "renderer": {"rss_kb": 0, "pss_kb": 0, "n": 0},
        "gpu": {"rss_kb": 0, "pss_kb": 0, "n": 0},
        "browser": {"rss_kb": 0, "pss_kb": 0, "n": 0},
        "other": {"rss_kb": 0, "pss_kb": 0, "n": 0},
    }
    for pid in seen:
        if pid == root_pid:
            continue
        try:
            cmd = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
        except Exception:
            continue
        low = cmd.lower()
        if not any(tok in low for tok in ("chrome", "chromium")):
            continue
        if "--type=renderer" in cmd:
            kind = "renderer"
        elif "--type=gpu-process" in cmd:
            kind = "gpu"
        elif "--type=" not in cmd:
            kind = "browser"
        else:
            kind = "other"
        rss_kb = pss_kb = 0
        try:
            for ln in pathlib.Path(f"/proc/{pid}/smaps_rollup").read_text(encoding="utf-8").splitlines():
                if ln.startswith("Rss:"):
                    rss_kb = int(ln.split()[1])
                elif ln.startswith("Pss:"):
                    pss_kb = int(ln.split()[1])
        except Exception:
            try:
                for ln in pathlib.Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
                    if ln.startswith("VmRSS:"):
                        rss_kb = int(ln.split()[1])
                        pss_kb = rss_kb
            except Exception:
                pass
        by_kind[kind]["rss_kb"] += rss_kb
        by_kind[kind]["pss_kb"] += pss_kb
        by_kind[kind]["n"] += 1

    ren_gpu_rss = (by_kind["renderer"]["rss_kb"] + by_kind["gpu"]["rss_kb"]) / 1024.0
    ren_gpu_pss = (by_kind["renderer"]["pss_kb"] + by_kind["gpu"]["pss_kb"]) / 1024.0
    tot_rss = sum(v["rss_kb"] for v in by_kind.values()) / 1024.0
    tot_pss = sum(v["pss_kb"] for v in by_kind.values()) / 1024.0
    return {
        "renderer_rss_mb": round(by_kind["renderer"]["rss_kb"] / 1024.0, 2),
        "renderer_pss_mb": round(by_kind["renderer"]["pss_kb"] / 1024.0, 2),
        "gpu_rss_mb": round(by_kind["gpu"]["rss_kb"] / 1024.0, 2),
        "gpu_pss_mb": round(by_kind["gpu"]["pss_kb"] / 1024.0, 2),
        "renderer_gpu_rss_mb": round(ren_gpu_rss, 2),
        "renderer_gpu_pss_mb": round(ren_gpu_pss, 2),
        "total_chrome_rss_mb": round(tot_rss, 2),
        "total_chrome_pss_mb": round(tot_pss, 2),
        "renderer_procs": by_kind["renderer"]["n"],
        "gpu_procs": by_kind["gpu"]["n"],
    }


def _cdp_memory_dump(cdp, page) -> dict:
    """Capture Chromium memory-infra detailed allocator totals across renderer + GPU."""
    evts = []
    done = []

    def _on_data(e):
        evts.extend(e.get("value", []))

    def _on_done(e):
        done.append(1)

    cdp.on("Tracing.dataCollected", _on_data)
    cdp.on("Tracing.tracingComplete", _on_done)
    try:
        cdp.send(
            "Tracing.start",
            {
                "traceConfig": {
                    "includedCategories": ["disabled-by-default-memory-infra"],
                    "memoryDumpConfig": {"triggers": []},
                },
                "transferMode": "ReportEvents",
            },
        )
        cdp.send("Tracing.requestMemoryDump", {"deterministic": True, "levelOfDetail": "detailed"})
        cdp.send("Tracing.end")
        for _ in range(150):
            if done:
                break
            page.wait_for_timeout(20)
    except Exception:
        pass

    totals = {
        "gpu_shared_images_b": 0,
        "gpu_total_b": 0,
        "cc_tile_memory_b": 0,
        "cc_image_memory_b": 0,
        "cc_resource_memory_b": 0,
        "skia_resource_cache_b": 0,
        "discardable_b": 0,
        "web_cache_images_b": 0,
        "partition_alloc_b": 0,
        "malloc_b": 0,
        "v8_main_b": 0,
        "blink_gc_b": 0,
        "html_img_objects": 0,
    }
    top_allocs: dict[str, int] = {}
    pid_seen: dict[int, dict] = {}
    for ev in evts:
        if ev.get("ph") != "v":
            continue
        pid = int(ev.get("pid") or 0)
        allocs = ((ev.get("args") or {}).get("dumps") or {}).get("allocators") or {}
        if not allocs:
            continue
        # Keep the latest dump per PID
        pid_seen[pid] = allocs

    def _sz(allocs: dict, key: str) -> int:
        v = allocs.get(key)
        if not isinstance(v, dict):
            return 0
        attrs = v.get("attrs") or {}
        s = (attrs.get("effective_size") or attrs.get("size") or {}).get("value")
        if not s:
            return 0
        try:
            return int(str(s), 16)
        except ValueError:
            return 0

    for pid, allocs in pid_seen.items():
        # Filter out browser UI chrome (DesktopNativeWidgetAura / LocationBarView) from cc/tile_memory
        is_browser_ui = any("DesktopNativeWidgetAura" in k or "LocationBarView" in k for k in allocs)
        totals["gpu_shared_images_b"] += _sz(allocs, "gpu/shared_images")
        totals["gpu_total_b"] += _sz(allocs, "gpu")
        if not is_browser_ui:
            totals["cc_tile_memory_b"] += _sz(allocs, "cc/tile_memory")
            totals["cc_image_memory_b"] += _sz(allocs, "cc/image_memory")
            for k in allocs:
                if k.count("/") <= 1:
                    val = _sz(allocs, k)
                    if val >= 256 * 1024:
                        top_allocs[k] = top_allocs.get(k, 0) + val
        totals["cc_resource_memory_b"] += _sz(allocs, "cc/resource_memory")
        totals["skia_resource_cache_b"] += _sz(allocs, "skia/sk_resource_cache")
        totals["discardable_b"] += _sz(allocs, "discardable")
        totals["web_cache_images_b"] += _sz(allocs, "web_cache/Image_resources")
        totals["partition_alloc_b"] += _sz(allocs, "partition_alloc")
        totals["malloc_b"] += _sz(allocs, "malloc")
        totals["v8_main_b"] += _sz(allocs, "v8/main")
        totals["blink_gc_b"] += _sz(allocs, "blink_objects")
        for k, v in allocs.items():
            if "HTMLImageElement" in k and isinstance(v, dict):
                oc = ((v.get("attrs") or {}).get("object_count") or {}).get("value")
                if oc:
                    try:
                        totals["html_img_objects"] += int(str(oc), 16)
                    except ValueError:
                        pass

    mb = lambda b: round(b / 1048576.0, 2)
    return {
        "gpu_shared_images_mb": mb(totals["gpu_shared_images_b"]),
        "gpu_total_mb": mb(totals["gpu_total_b"]),
        "cc_tile_memory_mb": mb(totals["cc_tile_memory_b"]),
        "cc_image_memory_mb": mb(totals["cc_image_memory_b"]),
        "cc_resource_memory_mb": mb(totals["cc_resource_memory_b"]),
        "skia_resource_cache_mb": mb(totals["skia_resource_cache_b"]),
        "discardable_mb": mb(totals["discardable_b"]),
        "web_cache_images_mb": mb(totals["web_cache_images_b"]),
        "partition_alloc_mb": mb(totals["partition_alloc_b"]),
        "malloc_mb": mb(totals["malloc_b"]),
        "v8_main_mb": mb(totals["v8_main_b"]),
        "blink_gc_mb": mb(totals["blink_gc_b"]),
        "html_img_objects": totals["html_img_objects"],
        "top_allocators_mb": {k: mb(v) for k, v in sorted(top_allocs.items(), key=lambda kv: -kv[1])[:12]},
    }


DOM_AUDIT_JS = r"""(dpr) => {
  const vpW = window.innerWidth, vpH = window.innerHeight;
  const imgs = [...document.querySelectorAll('img')];
  let totalImgs = imgs.length, decodedImgs = 0, visibleDecoded = 0, visibleBlank = 0;
  let decodedPxAll = 0, decodedPxUnique = 0, renderedPx = 0;
  let over2xStrict = 0, over2xCover = 0, over2xArea = 0, underSharp = 0;
  let offscreenDecoded = 0, farOffscreenDecoded = 0;
  const seenSrc = new Set();
  const over2xSamples = [];
  const bySection = {};

  function secOf(el) {
    if (el.closest('#herofaces')) return 'herofaces';
    if (el.closest('#livewall')) return 'livewall';
    if (el.closest('#siteshotgrids')) return 'siteshotgrids';
    if (el.closest('#shotgrid')) return 'shotgrid';
    if (el.closest('#cardpop')) return 'cardpop';
    return 'other';
  }

  for (const im of imgs) {
    const sec = secOf(im);
    const srec = bySection[sec] || (bySection[sec] = { total: 0, decoded: 0, decodedPx: 0, renderedPx: 0, over2x: 0, farOff: 0, visibleBlank: 0 });
    srec.total++;
    const r = im.getBoundingClientRect();
    const laidOut = r.width > 0.5 && r.height > 0.5;
    const onScreen = laidOut && r.bottom > 0 && r.top < vpH && r.right > 0 && r.left < vpW;
    // Also check clipping by an overflow:hidden / auto ancestor (e.g. .gspanel height:940px or .dragrow)
    let clippedOff = false;
    let farClipped = false;
    let p = im.parentElement;
    while (p && p !== document.body) {
      const cs = getComputedStyle(p);
      if (cs.overflowX === 'hidden' || cs.overflowX === 'auto' || cs.overflowX === 'scroll' ||
          cs.overflowY === 'hidden' || cs.overflowY === 'auto' || cs.overflowY === 'scroll') {
        const pr = p.getBoundingClientRect();
        if (r.right <= pr.left || r.left >= pr.right || r.bottom <= pr.top || r.top >= pr.bottom) {
          clippedOff = true;
          if (r.left > pr.right + vpW || r.right < pr.left - vpW || r.top > pr.bottom + vpH || r.bottom < pr.top - vpH) {
            farClipped = true;
          }
        }
      }
      p = p.parentElement;
    }
    const vis = onScreen && !clippedOff;
    const isDec = !!(im.complete && im.naturalWidth > 0 && im.naturalHeight > 0);
    if (vis && !isDec) {
      visibleBlank++;
      srec.visibleBlank++;
    }
    if (!isDec) continue;
    decodedImgs++;
    srec.decoded++;
    const natW = im.naturalWidth, natH = im.naturalHeight;
    const npx = natW * natH;
    decodedPxAll += npx;
    srec.decodedPx += npx;
    const srcKey = im.currentSrc || im.getAttribute('src') || '';
    if (srcKey && !seenSrc.has(srcKey)) {
      seenSrc.add(srcKey);
      decodedPxUnique += npx;
    }
    if (vis) visibleDecoded++;
    const farVp = !laidOut || r.bottom < -vpH || r.top > 2 * vpH || r.right < -vpW || r.left > 2 * vpW;
    if (!vis) offscreenDecoded++;
    if (farVp || farClipped) {
      farOffscreenDecoded++;
      srec.farOff++;
    }
    if (laidOut) {
      const physW = r.width * dpr, physH = r.height * dpr;
      const rpx = physW * physH;
      renderedPx += rpx;
      srec.renderedPx += rpx;
      const fit = getComputedStyle(im).objectFit || 'fill';
      const rw = natW / physW, rh = natH / physH;
      const strictRatio = Math.max(rw, rh);
      const coverRatio = fit === 'cover' ? Math.min(rw, rh) : strictRatio;
      const areaRatio = npx / rpx;
      if (strictRatio > 2.01) over2xStrict++;
      if (coverRatio > 2.01) {
        over2xCover++;
        srec.over2x++;
        if (over2xSamples.length < 10) {
          over2xSamples.push({
            sec,
            nat: natW + 'x' + natH,
            phys: Math.round(physW) + 'x' + Math.round(physH),
            ratio: Number(coverRatio.toFixed(2)),
            strict: Number(strictRatio.toFixed(2)),
            src: srcKey.slice(0, 64),
          });
        }
      }
      if (areaRatio > 4.04) over2xArea++;
      if (vis && coverRatio < 0.85 && !srcKey.startsWith('data:')) underSharp++;
    }
  }

  // Animations audit
  const allAnims = document.getAnimations ? document.getAnimations({ subtree: true }) : [];
  let animRunningTotal = 0, animRunningOffscreen = 0;
  const animSamples = [];
  for (const a of allAnims) {
    if (a.playState !== 'running') continue;
    animRunningTotal++;
    const tgt = a.effect && a.effect.target;
    let onScr = false;
    if (tgt && tgt.getBoundingClientRect) {
      const r = tgt.getBoundingClientRect();
      const cs = getComputedStyle(tgt);
      onScr = r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'
        && r.bottom > 0 && r.top < vpH && r.right > 0 && r.left < vpW;
    }
    if (!onScr) animRunningOffscreen++;
    if (animSamples.length < 12) {
      animSamples.push({
        name: a.animationName || a.transitionProperty || 'anim',
        target: tgt ? (tgt.tagName + (tgt.id ? '#' + tgt.id : '') + (tgt.className ? '.' + String(tgt.className).trim().replace(/\s+/g, '.') : '')) : '?',
        onScreen: onScr,
      });
    }
  }

  const secSummary = {};
  for (const [k, v] of Object.entries(bySection)) {
    secSummary[k] = {
      total: v.total,
      decoded: v.decoded,
      decoded_mb: Number((v.decodedPx * 4 / 1048576).toFixed(2)),
      rendered_mb: Number((v.renderedPx * 4 / 1048576).toFixed(2)),
      over2x: v.over2x,
      farOff: v.farOff,
      visibleBlank: v.visibleBlank,
    };
  }

  return {
    total_imgs: totalImgs,
    decoded_imgs: decodedImgs,
    visible_decoded: visibleDecoded,
    visible_blank: visibleBlank,
    decoded_rgba_mb: Number((decodedPxAll * 4 / 1048576).toFixed(2)),
    decoded_unique_rgba_mb: Number((decodedPxUnique * 4 / 1048576).toFixed(2)),
    rendered_rgba_mb: Number((renderedPx * 4 / 1048576).toFixed(2)),
    decoded_to_rendered_ratio: renderedPx > 0 ? Number((decodedPxAll / renderedPx).toFixed(2)) : 0,
    over_2x_strict: over2xStrict,
    over_2x_cover: over2xCover,
    over_2x_area: over2xArea,
    under_sharp_visible: underSharp,
    offscreen_decoded: offscreenDecoded,
    far_offscreen_decoded: farOffscreenDecoded,
    over2x_samples: over2xSamples,
    by_section: secSummary,
    anim_running_total: animRunningTotal,
    anim_running_offscreen: animRunningOffscreen,
    anim_samples: animSamples,
    hidden_state: document.visibilityState,
    site_panels: document.querySelectorAll('#siteshotgrids .gspanel').length,
    wall_tiles: document.querySelectorAll('#livewall .wtile').length,
    shots: document.querySelectorAll('#shotgrid .shot').length,
    hero_faces: document.querySelectorAll('#herofaces .hf').length,
    google_web_panels: document.querySelectorAll('#gstrip .gspanel').length,
    dom_nodes: document.getElementsByTagName('*').length,
  };
}"""


def _collect_layer_stats(cdp, page, dpr: int, latest_layers_box: list) -> dict:
    # Re-enable LayerTree on the active navigated document and nudge a frame so Chrome emits the current tree
    latest_layers_box.clear()
    try:
        cdp.send("LayerTree.disable")
    except Exception:
        pass
    try:
        cdp.send("LayerTree.enable")
        page.evaluate("""() => new Promise(r => requestAnimationFrame(() => {
            const x = document.body.style.transform;
            document.body.style.outlineOffset = '0px';
            requestAnimationFrame(() => { document.body.style.outlineOffset = ''; requestAnimationFrame(r); });
        }))""")
    except Exception:
        pass
    layers = latest_layers_box[-1] if latest_layers_box else []
    draws = [l for l in layers if l.get("drawsContent")]
    total_px = sum(int(l.get("width", 0)) * int(l.get("height", 0)) for l in draws)
    reasons_count: dict[str, int] = {}
    for l in draws:
        try:
            r = cdp.send("LayerTree.compositingReasons", {"layerId": l["layerId"]})
            for reason in r.get("compositingReasonIds") or r.get("compositingReasons") or []:
                reasons_count[reason] = reasons_count.get(reason, 0) + 1
        except Exception:
            pass
    return {
        "layers_total": len(layers),
        "layers_drawing": len(draws),
        "layers_backing_mb": round(total_px * dpr * dpr * 4 / 1048576.0, 2),
        "top_reasons": dict(sorted(reasons_count.items(), key=lambda kv: -kv[1])[:8]),
    }


def _launch_browser(pw):
    launch_args = ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"]
    try:
        return pw.chromium.launch(headless=True, args=launch_args)
    except Exception:
        return pw.chromium.launch(headless=True, channel="chrome", args=launch_args)


def _media_req_stats(records: list[dict]) -> dict:
    media = [r for r in records if r["route"] == "/media"]
    asset = [r for r in records if r["route"] == "/asset"]
    peak_media_ps = 0
    if media:
        ts = sorted(r["ts"] for r in media)
        lo = 0
        for hi, t in enumerate(ts):
            while ts[lo] < t - 1.0:
                lo += 1
            if hi - lo + 1 > peak_media_ps:
                peak_media_ps = hi - lo + 1
    return {
        "media_reqs": len(media),
        "media_ok": sum(1 for r in media if r["status"] == 200),
        "media_fail": sum(1 for r in media if r["status"] >= 400),
        "media_peak_per_s": peak_media_ps,
        "media_wire_kb": round(sum(r["wire_body_bytes"] for r in media) / 1024.0, 1),
        "asset_reqs": len(asset),
        "asset_ok": sum(1 for r in asset if r["status"] == 200),
        "asset_wire_kb": round(sum(r["wire_body_bytes"] for r in asset) / 1024.0, 1),
    }


def _close_card_popup_if_open(page):
    try:
        if page.locator("#cardpop.show").count() > 0:
            page.click("#cardclose")
            page.wait_for_timeout(150)
    except Exception:
        pass


def _set_tab_hidden(page, hidden: bool) -> None:
    """Toggle document.hidden/visibilityState + visibilitychange (headless Chrome ignores bring_to_front)."""
    page.evaluate(
        """(h) => {
          Object.defineProperty(Document.prototype, 'hidden', { configurable: true, get: () => h });
          Object.defineProperty(Document.prototype, 'visibilityState', { configurable: true, get: () => h ? 'hidden' : 'visible' });
          document.dispatchEvent(new Event('visibilitychange'));
        }""",
        bool(hidden),
    )


def _measure_whale_one(pw, ultra_dir: pathlib.Path, shim_dir: pathlib.Path, stub_port: int,
                       vp_name: str, vp_size: dict, dpr: int, throttle: bool,
                       shot_dir: pathlib.Path | None = None, tag: str = "") -> dict:
    """Launch an isolated Chromium for accurate per-scenario renderer+GPU RSS & memory-infra."""
    proc, err_fh, _err_path, base = _start_ultra_server_common(
        ultra_dir,
        scan_enabled=False,
        shim_dir=shim_dir,
        bin_dir=shim_dir.parent / "bin",
        extra_env={"ULTRA_BENCH_STUB_PORT": str(stub_port)},
    )
    proxy = WireMeterProxy("127.0.0.1", int(base.rsplit(":", 1)[1]))
    proxy.start()
    br = None
    non_loopback = []
    try:
        br = _launch_browser(pw)
        ctx = br.new_context(viewport=vp_size, device_scale_factor=dpr)
        page = ctx.new_page()

        def _on_req(req):
            u = urllib.parse.urlparse(req.url)
            if u.scheme in ("http", "https") and (u.hostname or "").lower() != "127.0.0.1":
                non_loopback.append(req.url)

        page.on("request", _on_req)
        cdp = ctx.new_cdp_session(page)
        latest_layers = []
        cdp.on("LayerTree.layerTreeDidChange", lambda e: latest_layers.append(e["layers"]) if e.get("layers") else None)
        cdp.send("LayerTree.enable")
        if throttle:
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
            cdp.send("Network.enable")
            cdp.send("Network.emulateNetworkConditions", FAST4G)

        proxy.reset_records("load")
        page.goto(f"{proxy.base_url}/s/whaleRep0001", wait_until="domcontentloaded", timeout=45000)

        # Wait until whale report + 40 gallery shots are added and replay has run ~6s
        page.wait_for_function(
            "() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot').length >= 40 && document.querySelectorAll('#livewall .wtile').length >= 20",
            timeout=45000,
        )
        # Let replay pump enough media images to fill panels and exercise image cache (~7s)
        deadline = time.monotonic() + (12.0 if throttle else 8.0)
        while time.monotonic() < deadline:
            panels = page.evaluate("() => document.querySelectorAll('#siteshotgrids .gspanel').length")
            if panels >= 16:
                page.wait_for_timeout(800)
                break
            page.wait_for_timeout(300)

        _close_card_popup_if_open(page)
        page.wait_for_timeout(400)

        if shot_dir is not None:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"{tag}whale-{vp_name}-top.png"))

        # 1. Top settled measurement
        dom_top = page.evaluate(DOM_AUDIT_JS, dpr)
        layers_top = _collect_layer_stats(cdp, page, dpr, latest_layers)
        mem_top = _cdp_memory_dump(cdp, page)
        rss_top = _chromium_proc_mem(os.getpid())

        # 2. Scroll to #shotsec (mid) and wait for lazy images to load
        page.evaluate("() => { const el = document.getElementById('shotsec'); if (el) el.scrollIntoView({behavior:'instant', block:'start'}); }")
        page.wait_for_timeout(900)
        _close_card_popup_if_open(page)
        if shot_dir is not None:
            page.screenshot(path=str(shot_dir / f"{tag}whale-{vp_name}-shots.png"))
        dom_mid = page.evaluate(DOM_AUDIT_JS, dpr)
        layers_mid = _collect_layer_stats(cdp, page, dpr, latest_layers)

        # 3. Scroll to bottom (all topbar / livewall / shots off screen)
        page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(600)
        dom_bot = page.evaluate(DOM_AUDIT_JS, dpr)
        mem_after_scroll = _cdp_memory_dump(cdp, page)
        rss_after_scroll = _chromium_proc_mem(os.getpid())

        # 4. Scroll back to top and verify no image went blank
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(700)
        dom_back_top = page.evaluate(DOM_AUDIT_JS, dpr)

        # Scroll back to #shotsec and verify no shot image went blank
        page.evaluate("() => { const el = document.getElementById('shotsec'); if (el) el.scrollIntoView({behavior:'instant', block:'start'}); }")
        page.wait_for_timeout(700)
        dom_back_shots = page.evaluate(DOM_AUDIT_JS, dpr)

        # 5. Hide tab (switch tab + enforce visibilitychange in headless Chrome)
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(200)
        tab2 = ctx.new_page()
        tab2.set_content("<p>other tab</p>")
        tab2.bring_to_front()
        _set_tab_hidden(page, True)
        page.wait_for_timeout(400)
        dom_hidden = page.evaluate(DOM_AUDIT_JS, dpr)
        _set_tab_hidden(page, False)
        tab2.close()

        req_stats = _media_req_stats(proxy.snapshot_records())
        if non_loopback:
            raise RuntimeError(f"Non-loopback requests blocked/detected: {non_loopback[:5]}")

        return {
            "top": {
                "rss": rss_top,
                "mem": mem_top,
                "dom": dom_top,
                "layers": layers_top,
            },
            "mid_shots": {
                "dom": dom_mid,
                "layers": layers_mid,
            },
            "bottom": {
                "dom": dom_bot,
                "rss": rss_after_scroll,
                "mem": mem_after_scroll,
            },
            "scroll_back_blank_top": dom_back_top["visible_blank"],
            "scroll_back_blank_shots": dom_back_shots["visible_blank"],
            "hidden": {
                "visibilityState": dom_hidden["hidden_state"],
                "anim_running_total": dom_hidden["anim_running_total"],
                "anim_samples": dom_hidden["anim_samples"],
            },
            "requests": req_stats,
        }
    finally:
        if br is not None:
            try:
                br.close()
            except Exception:
                pass
        proxy.stop()
        stop_proc(proc, err_fh)


def _measure_scan500_one(pw, ultra_src: pathlib.Path, asset_cache: pathlib.Path,
                         shim_dir: pathlib.Path, stub_port: int,
                         vp_name: str, vp_size: dict, dpr: int, throttle: bool,
                         shot_dir: pathlib.Path | None = None, tag: str = "") -> dict:
    """Stubbed live scan streaming >=500 wall images on desktop_2x or phone_2x."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="nmp-scan500-"))
    ultra_dir = work / "ultra"
    copy_ultra_tree(ultra_src, ultra_dir)
    write_stub_detection_map(ultra_dir, n_hosts=25)
    (ultra_dir / "pipeline_steps.py").write_text(SYNTH_PIPELINE_SRC, encoding="utf-8")

    # Configure SYNTH_PIPELINE_SRC to emit >=650 media URLs across 25 hosts so >=500 wall images land during scan
    cfg = {
        "n_hosts": 25,
        "init_links": 180,
        "burst_steps": 16,
        "leaks_per_step": 46,
        "step_interval": 0.45,
        "unchanged_pause": 0.0,
        "n_cse_thumbs": 36,
        "n_gallery": 20,
        "hold_before_exit": 32.0,
        "asset_cache": str(asset_cache),
    }
    cfg_path = work / "burst_cfg.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    pids_file = work / "pids.txt"

    proc, err_fh, _err_path, base = _start_ultra_server_common(
        ultra_dir,
        scan_enabled=True,
        shim_dir=shim_dir,
        bin_dir=shim_dir.parent / "bin",
        extra_env={
            "ULTRA_BENCH_STUB_PORT": str(stub_port),
            "ULTRA_RT_BURST_CFG": str(cfg_path),
            "ULTRA_PIDS_FILE": str(pids_file),
        },
        start_new_session=True,
    )
    proxy = WireMeterProxy("127.0.0.1", int(base.rsplit(":", 1)[1]))
    proxy.start()
    br = None
    non_loopback = []
    try:
        br = _launch_browser(pw)
        ctx = br.new_context(viewport=vp_size, device_scale_factor=dpr)
        page = ctx.new_page()

        def _on_req(req):
            u = urllib.parse.urlparse(req.url)
            if u.scheme in ("http", "https") and (u.hostname or "").lower() != "127.0.0.1":
                non_loopback.append(req.url)

        page.on("request", _on_req)
        cdp = ctx.new_cdp_session(page)
        latest_layers = []
        cdp.on("LayerTree.layerTreeDidChange", lambda e: latest_layers.append(e["layers"]) if e.get("layers") else None)
        cdp.send("LayerTree.enable")
        if throttle:
            cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
            cdp.send("Network.enable")
            cdp.send("Network.emulateNetworkConditions", FAST4G)

        # Start scan via API so page opens directly into scanning view
        req = urllib.request.Request(
            f"{base}/api/scan",
            data=json.dumps({"handle": "janedoee", "aliases": [], "no_variations": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            res = json.loads(r.read())
        slug = res["slug"]

        proxy.reset_records("scan")
        page.goto(f"{proxy.base_url}/s/{slug}", wait_until="domcontentloaded", timeout=45000)

        # Wait until scan is actively running and at least 150 /media requests have landed
        mid_sample = None
        hidden_sample = None
        t0 = time.monotonic()
        max_wait = 65.0 if throttle else 45.0
        while time.monotonic() - t0 < max_wait:
            recs = proxy.snapshot_records()
            m_ok = sum(1 for r in recs if r["route"] == "/media" and r["status"] == 200)
            phase = page.evaluate("() => document.body.classList.contains('phase-done') ? 'done' : 'scanning'")
            if mid_sample is None and m_ok >= 120:
                mid_dom = page.evaluate(DOM_AUDIT_JS, dpr)
                mid_layers = _collect_layer_stats(cdp, page, dpr, latest_layers)
                mid_rss = _chromium_proc_mem(os.getpid())
                mid_sample = {
                    "media_ok_at_sample": m_ok,
                    "phase": phase,
                    "rss": mid_rss,
                    "dom": mid_dom,
                    "layers": mid_layers,
                }
                # Check hidden animations while actively scanning
                tab2 = ctx.new_page()
                tab2.set_content("<p>other tab</p>")
                tab2.bring_to_front()
                _set_tab_hidden(page, True)
                page.wait_for_timeout(350)
                h_dom = page.evaluate(DOM_AUDIT_JS, dpr)
                hidden_sample = {
                    "visibilityState": h_dom["hidden_state"],
                    "anim_running_total": h_dom["anim_running_total"],
                    "anim_samples": h_dom["anim_samples"],
                }
                _set_tab_hidden(page, False)
                tab2.close()
                page.bring_to_front()
            if m_ok >= 500 or (phase == "done" and m_ok >= 400 and time.monotonic() - t0 > 22.0):
                break
            page.wait_for_timeout(400)

        page.wait_for_timeout(800)
        _close_card_popup_if_open(page)
        if shot_dir is not None:
            shot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot_dir / f"{tag}scan500-{vp_name}-end.png"))

        end_dom = page.evaluate(DOM_AUDIT_JS, dpr)
        end_layers = _collect_layer_stats(cdp, page, dpr, latest_layers)
        end_mem = _cdp_memory_dump(cdp, page)
        end_rss = _chromium_proc_mem(os.getpid())

        # Scroll down to bottom during/after 500-img scan and check offscreen animations
        page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(500)
        bot_dom = page.evaluate(DOM_AUDIT_JS, dpr)

        # Scroll back to top and check 0 blank images
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(600)
        back_dom = page.evaluate(DOM_AUDIT_JS, dpr)

        req_stats = _media_req_stats(proxy.snapshot_records())
        if non_loopback:
            raise RuntimeError(f"Non-loopback requests detected: {non_loopback[:5]}")

        return {
            "mid_scan": mid_sample,
            "hidden_during_scan": hidden_sample,
            "end": {
                "rss": end_rss,
                "mem": end_mem,
                "dom": end_dom,
                "layers": end_layers,
            },
            "bottom_offscreen_anims": bot_dom["anim_running_offscreen"],
            "bottom_anims_total": bot_dom["anim_running_total"],
            "scroll_back_blank_top": back_dom["visible_blank"],
            "requests": req_stats,
        }
    finally:
        if br is not None:
            try:
                br.close()
            except Exception:
                pass
        proxy.stop()
        stop_proc(proc, err_fh, pids_file=pids_file)
        shutil.rmtree(work, ignore_errors=True)


def _measure_server_thumbs(ultra_src: pathlib.Path, asset_cache: pathlib.Path,
                           shim_dir: pathlib.Path, stub_srv, stub_port: int) -> dict:
    """Measure server CPU ms/thumb, RSS delta, concurrency dedup, restart reuse, and stale-cache checks."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="nmp-srvthumb-"))
    ultra_dir = work / "ultra"
    copy_ultra_tree(ultra_src, ultra_dir)
    populate_demo_and_whale(ultra_dir, asset_cache)
    stats_path = work / "mem_stats.json"

    def _start():
        return _start_ultra_server_common(
            ultra_dir,
            scan_enabled=False,
            shim_dir=shim_dir,
            bin_dir=shim_dir.parent / "bin",
            extra_env={
                "ULTRA_BENCH_STUB_PORT": str(stub_port),
                "ULTRA_MEM_STATS_PATH": str(stats_path),
            },
        )

    def _fetch(url: str, webp: bool = True) -> tuple[int, bytes, str]:
        hdrs = {"Accept": "image/webp,image/*,*/*;q=0.8"} if webp else {"Accept": "image/jpeg,*/*;q=0.8"}
        req = urllib.request.Request(url, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            return e.code, e.read(), ""

    out = {}
    proc, err_fh, _ep, base = _start()
    try:
        # Warm up handler
        _fetch(f"{base}/healthz")
        gal_paths = [f"webscans/webscan_whale_gallery_imgs/site{i:02d}-example.jpg" for i in range(1, 41)]

        # 1. Cold /asset (40x 1200x900 -> w=520 webp)
        rss0, _ = _proc_rss_hwm_mb(proc.pid)
        cpu0 = _proc_cpu_ms(proc.pid)
        st0 = _read_mem_stats(proc.pid, stats_path)
        t0 = time.perf_counter()
        cold_bytes = 0
        for gp in gal_paths:
            code, b, _ = _fetch(f"{base}/asset?p={urllib.parse.quote(gp)}&w=520")
            assert code == 200 and len(b) > 100, f"/asset cold failed: {code}"
            cold_bytes += len(b)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        cpu1 = _proc_cpu_ms(proc.pid)
        rss1, hwm1 = _proc_rss_hwm_mb(proc.pid)
        st1 = _read_mem_stats(proc.pid, stats_path)
        d1 = _diff_dict(st0, st1)
        out["asset_cold_40"] = {
            "cpu_ms_total": round(cpu1 - cpu0, 2),
            "cpu_ms_per_thumb": round((cpu1 - cpu0) / 40.0, 2),
            "wall_ms_per_thumb": round(wall_ms / 40.0, 2),
            "rss_delta_mb": round(rss1 - rss0, 2),
            "rss_after_mb": rss1,
            "hwm_mb": hwm1,
            "pil_save_calls": d1.get("pil_save_calls", 0),
            "avg_kb": round(cold_bytes / 40.0 / 1024.0, 1),
        }

        # 2. Warm /asset repeat (same 40)
        cpu0 = _proc_cpu_ms(proc.pid)
        st0 = _read_mem_stats(proc.pid, stats_path)
        t0 = time.perf_counter()
        for gp in gal_paths:
            code, b, _ = _fetch(f"{base}/asset?p={urllib.parse.quote(gp)}&w=520")
            assert code == 200
        wall_ms = (time.perf_counter() - t0) * 1000.0
        cpu1 = _proc_cpu_ms(proc.pid)
        st1 = _read_mem_stats(proc.pid, stats_path)
        d2 = _diff_dict(st0, st1)
        out["asset_warm_40"] = {
            "cpu_ms_total": round(cpu1 - cpu0, 2),
            "cpu_ms_per_thumb": round((cpu1 - cpu0) / 40.0, 2),
            "wall_ms_per_thumb": round(wall_ms / 40.0, 2),
            "pil_save_calls": d2.get("pil_save_calls", 0),
        }

        # 3. Concurrent 8-way request for ONE uncached /asset file
        conc_p = ultra_dir / "webscans" / "conc_test.jpg"
        conc_p.write_bytes(make_synthetic_jpeg(1400, 1050, seed=999, quality=88, skin_tone=False))
        st0 = _read_mem_stats(proc.pid, stats_path)
        conc_url = f"{base}/asset?p=webscans/conc_test.jpg&w=480"
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(_fetch, conc_url) for _ in range(8)]
            results = [f.result() for f in futs]
        st1 = _read_mem_stats(proc.pid, stats_path)
        d3 = _diff_dict(st0, st1)
        shas = {hashlib.sha256(b).hexdigest()[:12] for c, b, _ in results if c == 200 and len(b) > 100}
        out["asset_concurrent_8"] = {
            "ok_count": sum(1 for c, b, _ in results if c == 200 and len(b) > 100),
            "distinct_hashes": len(shas),
            "pil_save_calls": d3.get("pil_save_calls", 0),
        }

        # 4. Cold + Warm + Concurrent /media (40 distinct + 8-way concurrent on 1 URL)
        media_urls = [f"https://site{(i % 20) + 1:02d}.example/media/janedoee-m-{i:04d}.jpg" for i in range(40)]
        rss0, _ = _proc_rss_hwm_mb(proc.pid)
        cpu0 = _proc_cpu_ms(proc.pid)
        st0 = _read_mem_stats(proc.pid, stats_path)
        t0 = time.perf_counter()
        for mu in media_urls:
            code, b, _ = _fetch(f"{base}/media?u={urllib.parse.quote(mu, safe='')}&w=360")
            assert code == 200 and len(b) > 100, f"/media cold failed: {code}"
        wall_ms = (time.perf_counter() - t0) * 1000.0
        cpu1 = _proc_cpu_ms(proc.pid)
        rss1, hwm1 = _proc_rss_hwm_mb(proc.pid)
        st1 = _read_mem_stats(proc.pid, stats_path)
        d4 = _diff_dict(st0, st1)
        out["media_cold_40"] = {
            "cpu_ms_total": round(cpu1 - cpu0, 2),
            "cpu_ms_per_thumb": round((cpu1 - cpu0) / 40.0, 2),
            "wall_ms_per_thumb": round(wall_ms / 40.0, 2),
            "rss_delta_mb": round(rss1 - rss0, 2),
            "rss_after_mb": rss1,
            "hwm_mb": hwm1,
            "pil_save_calls": d4.get("pil_save_calls", 0),
        }

        # Warm /media repeat
        cpu0 = _proc_cpu_ms(proc.pid)
        st0 = _read_mem_stats(proc.pid, stats_path)
        for mu in media_urls:
            code, b, _ = _fetch(f"{base}/media?u={urllib.parse.quote(mu, safe='')}&w=360")
            assert code == 200
        cpu1 = _proc_cpu_ms(proc.pid)
        st1 = _read_mem_stats(proc.pid, stats_path)
        d5 = _diff_dict(st0, st1)
        out["media_warm_40"] = {
            "cpu_ms_total": round(cpu1 - cpu0, 2),
            "cpu_ms_per_thumb": round((cpu1 - cpu0) / 40.0, 2),
            "pil_save_calls": d5.get("pil_save_calls", 0),
        }

        # Concurrent 8-way request for ONE uncached /media URL
        conc_mu = "https://site01.example/media/janedoee-conc-8way.jpg"
        reqs_before = len(stub_srv.requests)
        st0 = _read_mem_stats(proc.pid, stats_path)
        conc_murl = f"{base}/media?u={urllib.parse.quote(conc_mu, safe='')}&w=360"
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(_fetch, conc_murl) for _ in range(8)]
            mres = [f.result() for f in futs]
        st1 = _read_mem_stats(proc.pid, stats_path)
        d6 = _diff_dict(st0, st1)
        stub_hits = sum(1 for r in stub_srv.requests[reqs_before:] if "janedoee-conc-8way" in r["url"])
        out["media_concurrent_8"] = {
            "ok_count": sum(1 for c, b, _ in mres if c == 200 and len(b) > 100),
            "upstream_fetches": stub_hits,
            "pil_save_calls": d6.get("pil_save_calls", 0),
        }

        # Failed /media caching check: request 404 URL, see if it's stuck cached
        bad_mu = "https://site01.example/not-found-transient.jpg"
        c1, _, _ = _fetch(f"{base}/media?u={urllib.parse.quote(bad_mu, safe='')}&w=360")
        reqs_mid = len(stub_srv.requests)
        c2, _, _ = _fetch(f"{base}/media?u={urllib.parse.quote(bad_mu, safe='')}&w=360")
        retry_hit_upstream = any("not-found-transient" in r["url"] for r in stub_srv.requests[reqs_mid:])
        out["media_failed_not_cached"] = {
            "status_1": c1,
            "status_2": c2,
            "retried_upstream": retry_hit_upstream,
        }
    finally:
        stop_proc(proc, err_fh)

    # 5. Post-restart /asset reuse (restart fresh server on same ultra_dir)
    if stats_path.exists():
        stats_path.unlink()
    proc2, err_fh2, _ep2, base2 = _start()
    try:
        _fetch(f"{base2}/healthz")
        cpu0 = _proc_cpu_ms(proc2.pid)
        st0 = _read_mem_stats(proc2.pid, stats_path)
        t0 = time.perf_counter()
        for gp in gal_paths:
            code, b, _ = _fetch(f"{base2}/asset?p={urllib.parse.quote(gp)}&w=520")
            assert code == 200 and len(b) > 100
        wall_ms = (time.perf_counter() - t0) * 1000.0
        cpu1 = _proc_cpu_ms(proc2.pid)
        st1 = _read_mem_stats(proc2.pid, stats_path)
        d_res = _diff_dict(st0, st1)
        out["asset_post_restart_40"] = {
            "cpu_ms_total": round(cpu1 - cpu0, 2),
            "cpu_ms_per_thumb": round((cpu1 - cpu0) / 40.0, 2),
            "wall_ms_per_thumb": round(wall_ms / 40.0, 2),
            "pil_save_calls": d_res.get("pil_save_calls", 0),
        }
    finally:
        stop_proc(proc2, err_fh2)
        shutil.rmtree(work, ignore_errors=True)

    return out


def _measure_failure_rates(pw, ultra_dir: pathlib.Path, shim_dir: pathlib.Path,
                           asset_cache: pathlib.Path, fail_pcts=(0, 50, 80, 100)) -> dict:
    """Test whale report open at 0 / 50 / 80 / 100% failing /media images."""
    # Reuse start_stub_server's _ExampleStubServer by monkeypatching its dispatch with a failure rate
    stub_srv, stub_port = start_stub_server(asset_cache)
    orig_dispatch = stub_srv.dispatch
    fail_pct_box = [0]

    def _fail_dispatch(host, scheme, path_q, t0):
        pct = fail_pct_box[0]
        if pct > 0 and "/media/" in path_q:
            h = int(hashlib.md5((host + path_q).encode()).hexdigest()[:8], 16) % 100
            if h < pct:
                return 404, "text/plain", b"not found", None
        return orig_dispatch(host, scheme, path_q, t0)

    stub_srv.dispatch = _fail_dispatch
    results = {}
    try:
        for pct in fail_pcts:
            fail_pct_box[0] = pct
            proc, err_fh, _ep, base = _start_ultra_server_common(
                ultra_dir,
                scan_enabled=False,
                shim_dir=shim_dir,
                bin_dir=shim_dir.parent / "bin",
                extra_env={"ULTRA_BENCH_STUB_PORT": str(stub_port)},
            )
            proxy = WireMeterProxy("127.0.0.1", int(base.rsplit(":", 1)[1]))
            proxy.start()
            br = None
            try:
                br = _launch_browser(pw)
                ctx = br.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
                page = ctx.new_page()
                proxy.reset_records(f"fail_{pct}")
                page.goto(f"{proxy.base_url}/s/whaleRep0001", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_function(
                    "() => document.body.classList.contains('phase-done') && document.querySelectorAll('#shotgrid .shot').length >= 40",
                    timeout=45000,
                )
                # Let replay run 10s so full /media burst is observed
                page.wait_for_timeout(10000)
                _close_card_popup_if_open(page)
                dom = page.evaluate(DOM_AUDIT_JS, 2)
                reqs = _media_req_stats(proxy.snapshot_records())
                results[f"fail_{pct}pct"] = {
                    "media_reqs": reqs["media_reqs"],
                    "media_ok": reqs["media_ok"],
                    "media_fail": reqs["media_fail"],
                    "media_peak_per_s": reqs["media_peak_per_s"],
                    "site_panels": dom["site_panels"],
                    "wall_tiles": dom["wall_tiles"],
                    "shots": dom["shots"],
                    "hero_faces": dom["hero_faces"],
                    "google_web_panels": dom["google_web_panels"],
                }
            finally:
                if br is not None:
                    br.close()
                proxy.stop()
                stop_proc(proc, err_fh)
    finally:
        stub_srv.stop()
    return results


def _agg_num(vals):
    vs = [v for v in vals if v is not None]
    if not vs:
        return {"median": None, "worst": None, "runs": []}
    return {
        "median": round(statistics.median(vs), 2),
        "worst": round(max(vs), 2),
        "runs": [round(v, 2) for v in vs],
    }


def _extract_whale_flat(row: dict) -> dict:
    t = row["top"]
    b = row["bottom"]
    h = row["hidden"]
    return {
        "ren_gpu_rss_mb": t["rss"]["renderer_gpu_rss_mb"],
        "ren_gpu_pss_mb": t["rss"]["renderer_gpu_pss_mb"],
        "ren_gpu_rss_after_scroll_mb": b["rss"]["renderer_gpu_rss_mb"],
        "discardable_mb": t["mem"]["discardable_mb"],
        "cc_image_memory_mb": t["mem"]["cc_image_memory_mb"],
        "gpu_shared_images_mb": t["mem"]["gpu_shared_images_mb"],
        "cc_tile_memory_mb": t["mem"]["cc_tile_memory_mb"],
        "web_cache_images_mb": t["mem"]["web_cache_images_mb"],
        "total_image_mem_mb": round(t["mem"]["cc_image_memory_mb"] + t["mem"]["gpu_shared_images_mb"] + t["mem"]["discardable_mb"] + t["mem"]["skia_resource_cache_mb"] + t["mem"]["web_cache_images_mb"], 2),
        "decoded_rgba_mb": t["dom"]["decoded_rgba_mb"],
        "decoded_unique_rgba_mb": t["dom"]["decoded_unique_rgba_mb"],
        "rendered_rgba_mb": t["dom"]["rendered_rgba_mb"],
        "decoded_to_rendered_ratio": t["dom"]["decoded_to_rendered_ratio"],
        "over_2x_cover": t["dom"]["over_2x_cover"],
        "over_2x_strict": t["dom"]["over_2x_strict"],
        "over_2x_area": t["dom"]["over_2x_area"],
        "under_sharp_visible": t["dom"]["under_sharp_visible"],
        "far_offscreen_decoded_top": t["dom"]["far_offscreen_decoded"],
        "far_offscreen_decoded_bot": b["dom"]["far_offscreen_decoded"],
        "anim_running_top": t["dom"]["anim_running_total"],
        "anim_offscreen_top": t["dom"]["anim_running_offscreen"],
        "anim_offscreen_bot": b["dom"]["anim_running_offscreen"],
        "anim_running_hidden": h["anim_running_total"],
        "layers_drawing_top": t["layers"]["layers_drawing"],
        "layers_backing_top_mb": t["layers"]["layers_backing_mb"],
        "layers_drawing_mid": row["mid_shots"]["layers"]["layers_drawing"],
        "layers_backing_mid_mb": row["mid_shots"]["layers"]["layers_backing_mb"],
        "scroll_back_blank_top": row["scroll_back_blank_top"],
        "scroll_back_blank_shots": row["scroll_back_blank_shots"],
        "media_reqs": row["requests"]["media_reqs"],
        "media_peak_per_s": row["requests"]["media_peak_per_s"],
        "site_panels": t["dom"]["site_panels"],
        "wall_tiles": t["dom"]["wall_tiles"],
        "shots": t["dom"]["shots"],
    }


def _extract_scan_flat(row: dict) -> dict:
    e = row["end"]
    h = row.get("hidden_during_scan") or {}
    m = row.get("mid_scan") or {}
    return {
        "ren_gpu_rss_mb": e["rss"]["renderer_gpu_rss_mb"],
        "ren_gpu_pss_mb": e["rss"]["renderer_gpu_pss_mb"],
        "discardable_mb": e["mem"]["discardable_mb"],
        "cc_image_memory_mb": e["mem"]["cc_image_memory_mb"],
        "gpu_shared_images_mb": e["mem"]["gpu_shared_images_mb"],
        "cc_tile_memory_mb": e["mem"]["cc_tile_memory_mb"],
        "web_cache_images_mb": e["mem"]["web_cache_images_mb"],
        "total_image_mem_mb": round(e["mem"]["cc_image_memory_mb"] + e["mem"]["gpu_shared_images_mb"] + e["mem"]["discardable_mb"] + e["mem"]["skia_resource_cache_mb"] + e["mem"]["web_cache_images_mb"], 2),
        "decoded_rgba_mb": e["dom"]["decoded_rgba_mb"],
        "decoded_unique_rgba_mb": e["dom"]["decoded_unique_rgba_mb"],
        "over_2x_cover": e["dom"]["over_2x_cover"],
        "over_2x_strict": e["dom"]["over_2x_strict"],
        "far_offscreen_decoded": e["dom"]["far_offscreen_decoded"],
        "anim_mid_total": m["dom"]["anim_running_total"] if m else None,
        "anim_hidden_scan": h.get("anim_running_total"),
        "anim_offscreen_bot": row["bottom_offscreen_anims"],
        "layers_drawing": e["layers"]["layers_drawing"],
        "layers_backing_mb": e["layers"]["layers_backing_mb"],
        "scroll_back_blank_top": row["scroll_back_blank_top"],
        "media_ok": row["requests"]["media_ok"],
        "media_peak_per_s": row["requests"]["media_peak_per_s"],
        "site_panels": e["dom"]["site_panels"],
        "wall_tiles": e["dom"]["wall_tiles"],
    }


def _print_table(res: dict) -> None:
    cmp_mode = res["compare"]
    print(f"\n=== Ultra NMP Memory/Image/Anim/Layer/Thumb Benchmark ({res['mode']}, runs={res['runs_per_side']}, load={res['loadavg_start']}->{res['loadavg_end']}, {res['elapsed_s']}s) ===")

    def _f(m):
        if not m or m.get("median") is None:
            return "n/a"
        return f"{m['median']} / {m['worst']}"

    if "whale" in res["pr"]:
        print("\n--- WHALE REPORT (median / worst) ---")
        for vp in res["pr"]["whale"]:
            print(f"  [{vp}]")
            p = res["pr"]["whale"][vp]["summary"]
            b = res["base"]["whale"][vp]["summary"] if cmp_mode else None
            for k in p:
                if cmp_mode:
                    print(f"    {k:30s}: {_f(b[k])} -> {_f(p[k])}")
                else:
                    print(f"    {k:30s}: {_f(p[k])}")
            raw0 = res["pr"]["whale"][vp]["raw_run0"]
            print(f"    by_section (top, run0)        : {raw0['top']['dom']['by_section']}")
            if raw0["top"]["dom"]["over2x_samples"]:
                print(f"    over2x samples (run0)         : {raw0['top']['dom']['over2x_samples'][:4]}")
            if raw0["top"]["dom"]["anim_samples"]:
                print(f"    anims top (run0)              : {raw0['top']['dom']['anim_samples'][:4]}")
            if raw0["hidden"]["anim_samples"]:
                print(f"    anims hidden (run0)           : {raw0['hidden']['anim_samples'][:4]}")
            print(f"    layer reasons top/mid (run0)  : {raw0['top']['layers']['top_reasons']} | {raw0['mid_shots']['layers']['top_reasons']}")
            print(f"    top allocators MB (top, run0) : {raw0['top']['mem'].get('top_allocators_mb')}")

    if "scan_500" in res["pr"]:
        print("\n--- STUBBED SCAN ~500 WALL IMAGES (median / worst) ---")
        for vp in res["pr"]["scan_500"]:
            print(f"  [{vp}]")
            p = res["pr"]["scan_500"][vp]["summary"]
            b = res["base"]["scan_500"][vp]["summary"] if cmp_mode else None
            for k in p:
                if cmp_mode:
                    print(f"    {k:30s}: {_f(b[k])} -> {_f(p[k])}")
                else:
                    print(f"    {k:30s}: {_f(p[k])}")
            raw0 = res["pr"]["scan_500"][vp]["raw_run0"]
            print(f"    layer reasons end (run0)      : {raw0['end']['layers']['top_reasons']}")
            print(f"    top allocators MB (end, run0) : {raw0['end']['mem'].get('top_allocators_mb')}")

    if "server_thumbs" in res["pr"]:
        print("\n--- SERVER THUMBNAILS (median / worst or run0) ---")
        for k, v in res["pr"]["server_thumbs"].items():
            if cmp_mode:
                bv = res["base"]["server_thumbs"][k]
                print(f"  {k:24s}: {bv} -> {v}")
            else:
                print(f"  {k:24s}: {v}")

    if "failures" in res["pr"]:
        print("\n--- FAILING /media IMAGES (0 / 50 / 80 / 100%) ---")
        for k, v in res["pr"]["failures"].items():
            if cmp_mode:
                bv = res["base"]["failures"][k]
                print(f"  {k:14s}: {bv} -> {v}")
            else:
                print(f"  {k:14s}: {v}")


def run_benchmark(args):
    from playwright.sync_api import sync_playwright

    prev_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    t_start = time.perf_counter()
    compare = bool(args.compare_ultra)
    sides = ["base", "pr"] if compare else ["pr"]
    srcs = {"pr": pathlib.Path(args.ultra_dir).resolve() if args.ultra_dir else ULTRA_SRC}
    if compare:
        srcs["base"] = pathlib.Path(args.compare_ultra).resolve()

    if compare:
        order = []
        for i in range(args.runs):
            order.extend(["base", "pr"] if i % 2 == 0 else ["pr", "base"])
    else:
        order = ["pr"] * args.runs

    tmp = tempfile.TemporaryDirectory(prefix="ultra-nmp-bench-")
    root_tmp = pathlib.Path(tmp.name)
    shim_dir = root_tmp / "shim"
    bin_dir = root_tmp / "bin"
    asset_cache = root_tmp / "assets"
    write_mem_sitecustomize(shim_dir, bin_dir=bin_dir)

    dirs = {}
    for side in sides:
        d = root_tmp / f"ultra-{side}"
        copy_ultra_tree(srcs[side], d)
        populate_demo_and_whale(d, asset_cache)
        dirs[side] = d

    results = {
        "mode": args.mode,
        "compare": compare,
        "runs_per_side": args.runs,
        "order": order,
        "loadavg_start": read_loadavg(),
        "errors": [],
    }
    for side in sides:
        results[side] = {}

    stub_srv = None
    had_failure = False
    shot_dir = pathlib.Path(args.out) if args.out else None

    try:
        stub_srv, stub_port = start_stub_server(asset_cache)

        if args.mode in ("all", "thumbs"):
            bucket = {side: [] for side in sides}
            for side in order:
                bucket[side].append(_measure_server_thumbs(srcs[side], asset_cache, shim_dir, stub_srv, stub_port))
            for side in sides:
                # Aggregate numeric fields across runs using median
                rows = bucket[side]
                agg = {}
                for sec in rows[0]:
                    agg[sec] = {}
                    for k, v in rows[0][sec].items():
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            agg[sec][k] = round(statistics.median(r[sec][k] for r in rows), 2)
                        else:
                            agg[sec][k] = v
                results[side]["server_thumbs"] = agg

        if args.mode in ("all", "whale", "scan", "failures"):
            vps = [vp for vp in VIEWPORTS_2X if not args.only_vp or vp[0] == args.only_vp]
            with sync_playwright() as pw:
                if args.mode in ("all", "whale"):
                    for side in sides:
                        results[side]["whale"] = {}
                    for vp_name, vp_size, dpr, throttle in vps:
                        bucket = {side: [] for side in sides}
                        seen_shot = set()
                        for side in order:
                            sd = None
                            if shot_dir is not None and side not in seen_shot:
                                seen_shot.add(side)
                                sd = shot_dir
                            tag = f"{side}-" if compare else ""
                            bucket[side].append(_measure_whale_one(
                                pw, dirs[side], shim_dir, stub_port,
                                vp_name, vp_size, dpr, throttle, shot_dir=sd, tag=tag,
                            ))
                        for side in sides:
                            flats = [_extract_whale_flat(r) for r in bucket[side]]
                            summary = {k: _agg_num([f[k] for f in flats]) for k in flats[0]}
                            results[side]["whale"][vp_name] = {
                                "summary": summary,
                                "raw_run0": bucket[side][0],
                            }

                if args.mode in ("all", "scan"):
                    for side in sides:
                        results[side]["scan_500"] = {}
                    for vp_name, vp_size, dpr, throttle in vps:
                        bucket = {side: [] for side in sides}
                        seen_shot = set()
                        for side in order:
                            sd = None
                            if shot_dir is not None and side not in seen_shot:
                                seen_shot.add(side)
                                sd = shot_dir
                            tag = f"{side}-" if compare else ""
                            bucket[side].append(_measure_scan500_one(
                                pw, srcs[side], asset_cache, shim_dir, stub_port,
                                vp_name, vp_size, dpr, throttle, shot_dir=sd, tag=tag,
                            ))
                        for side in sides:
                            flats = [_extract_scan_flat(r) for r in bucket[side]]
                            summary = {k: _agg_num([f[k] for f in flats]) for k in flats[0]}
                            results[side]["scan_500"][vp_name] = {
                                "summary": summary,
                                "raw_run0": bucket[side][0],
                            }

                if args.mode in ("all", "failures"):
                    for side in sides:
                        results[side]["failures"] = _measure_failure_rates(pw, dirs[side], shim_dir, asset_cache)
    except Exception as exc:
        had_failure = True
        results["errors"].append(str(exc))
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        if stub_srv is not None:
            stub_srv.stop()
        tmp.cleanup()

    results["loadavg_end"] = read_loadavg()
    results["elapsed_s"] = round(time.perf_counter() - t_start, 1)

    if args.json:
        jp = pathlib.Path(args.json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(results, indent=2), encoding="utf-8")

    _print_table(results)
    if had_failure:
        for e in results["errors"]:
            print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    return results


def main():
    ap = argparse.ArgumentParser(description="Repeatable ultra/ memory, image, animation & thumb benchmark (NMP).")
    ap.add_argument("--mode", choices=["all", "whale", "scan", "thumbs", "failures"], default="all")
    ap.add_argument("--only-vp", choices=["desktop_2x", "phone_2x"], default="")
    ap.add_argument("--runs", type=int, default=1, help="Runs per side (ABBA interleaved with --compare-ultra)")
    ap.add_argument("--out", default="", help="Optional dir for screenshots")
    ap.add_argument("--json", default="", help="Optional path to write JSON summary")
    ap.add_argument("--ultra-dir", default="", help="Optional path to ultra/ tree to benchmark")
    ap.add_argument("--compare-ultra", default="", help="Base ultra/ dir for interleaved ABBA A/B run")
    args = ap.parse_args()
    run_benchmark(args)


if __name__ == "__main__":
    main()
