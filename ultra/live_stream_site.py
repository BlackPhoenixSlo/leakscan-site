#!/usr/bin/env python3
"""
live_stream_site.py — a multi-user LIVE leak-report app ("watch the leaks come in").

Like public_app.py, but LIVE: hit Start and a real deep scan runs while you watch — first the
Google/CSE images + index data print, then the deep crawl streams every de-duplicated leak image
into the wall as it's found. MANY people can run and watch their OWN scans at once: each scan mints
its own unguessable slug and a shareable **/s/<slug>** report link (▸ Copy report link), exactly like
public_app.py's /s/<slug> share. Every API call carries ?job=<slug>, so sessions are fully isolated.

- Each scan runs on its OWN webscan_<sha1(slug)> scratch prefix (never collides / cross-deletes).
- The pipeline runs in TWO live phases: 1) scan,cse,gshots (Google/CSE evidence first) then
  2) seed,crawl,clean,triage,gallery,export (the deep scrape streams in, de-duplicated).
- Videos with no thumbnail are skipped on the wall; links are de-duped (normalized) from the start.
- The exact full-run command stays on screen (copy to reproduce); a "Collected links" box exports
  the complete de-duped list + a raw-vs-kept diff for later verification.
- Concurrency: up to MAX_LIVE_SCANS scans admitted (else 'busy'); the pipeline subprocess itself is
  serialized (shared slugs_cache.json) so a queued scan just waits its turn.

Stdlib only (ThreadingHTTPServer + SSE), matching public_app.py's http.server style.

    python3 live_stream_site.py                       # multi-user live app, port 8090
    PORT=9100 python3 live_stream_site.py --no-open
    REPORT_PREFIX=creatorj python3 live_stream_site.py   # open ONE existing campaign on /
    python3 live_stream_site.py --mode replay --rate 60      # legacy: TEST the stream plumbing
"""
from __future__ import annotations
import argparse, collections, gzip, hashlib, html, itertools, json, os, random, re, secrets, select as _select, socket as _socket, sys, threading, time, webbrowser, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit as _urlsplit

import google_browser
import mega_packs

HERE = os.path.dirname(os.path.abspath(__file__))
LIVE_TOKEN = os.environ.get("LIVE_TOKEN", "")   # if set, gate all routes behind ?t=<token>


def _load_env_file(path):
    """Tiny stdlib .env loader (so DM_*/DEEPSEEK_* work without importing web_common)."""
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#") and "=" in ln:
                    k, v = ln.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


_load_env_file(os.path.join(HERE, ".env"))

DM = {"instagram": os.environ.get("DM_INSTAGRAM", ""),
      "whatsapp": os.environ.get("DM_WHATSAPP", ""),
      "telegram": os.environ.get("DM_TELEGRAM", "")}
PIPELINE = os.path.join(HERE, "pipeline_steps.py")
KB_FILE = os.path.join(HERE, "kb.json")
SCAN_ENABLED = os.environ.get("SCAN_ENABLED", "1").lower() in ("1", "true", "yes") \
    and os.path.exists(PIPELINE)

# Optional DeepSeek chat + subprocess helpers — reuse the existing modules when present
# (they ship on the local box; a minimal deploy without them degrades gracefully).
try:
    import web_common as _wc          # noqa: N813
    import chat_proxy as _chat
    _HAVE_CHAT = bool(os.environ.get("DEEPSEEK_API_KEY"))
except Exception:
    _wc = _chat = None
    _HAVE_CHAT = False

VID_EXT = (".mp4", ".webm", ".mov", ".m4v", ".ts")
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")


def kind_of(url: str) -> str:
    u = url.lower().split("?", 1)[0]
    if u.endswith(VID_EXT) or "preview.mp4" in u or "/mp4/" in u:
        return "video"
    if u.endswith(IMG_EXT):
        return "image"
    return "media"


def _dash_to_domain(stem: str) -> str:
    """'thefappening-plus' -> 'thefappening.plus' (gallery filename → host)."""
    i = stem.rfind("-")
    return (stem[:i] + "." + stem[i + 1:]) if i > 0 else stem


def _rel(path: str) -> str:
    return os.path.relpath(os.path.abspath(path), HERE)


IMGX = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")

_CACHE_LOCK = threading.Lock()
_CSE_CACHE: "collections.OrderedDict" = collections.OrderedDict()
_MEGA_CACHE: "collections.OrderedDict" = collections.OrderedDict()
_CAT_CACHE: "collections.OrderedDict" = collections.OrderedDict()
_REP_CACHE: "collections.OrderedDict" = collections.OrderedDict()
_CRAWL_REP_CACHE: "collections.OrderedDict" = collections.OrderedDict()
_LINKS_CACHE: "collections.OrderedDict" = collections.OrderedDict()


def _file_sig(path: str):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _lru_get(cache, key):
    with _CACHE_LOCK:
        val = cache.get(key)
        if val is not None:
            cache.move_to_end(key)
        return val


def _lru_put(cache, key, val, cap: int = 32):
    with _CACHE_LOCK:
        cache[key] = val
        cache.move_to_end(key)
        while len(cache) > cap:
            cache.popitem(last=False)


def _load_cse_raw(prefix: str):
    if not prefix:
        return None
    base = os.path.basename(prefix)
    for cand in (os.path.join(HERE, f"{prefix}.cse.json"),
                 os.path.join(HERE, "campaigns", base, f"{base}.cse.json")):
        sig = _file_sig(cand)
        if sig is None:
            continue
        key = (cand, sig)
        hit = _lru_get(_CSE_CACHE, key)
        if hit is not None:
            return hit
        try:
            with open(cand, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        _lru_put(_CSE_CACHE, key, d, cap=16)
        return d
    return None


def _load_cse_thumbs(prefix: str, limit: int = 40) -> list:
    """CSE Google-Images thumbnails as base64 data: URIs from {prefix}.cse.json — REAL, Google-indexed
    leak images (encrypted-tbn0.gstatic.com), relevance-matched and self-contained (they load instantly
    and can't be hotlink-blocked). The CORRECT source for the Google-evidence masonry — never the raw
    crawl chrome (picazor flags/mascots) that only survived because it happened to load."""
    d = _load_cse_raw(prefix)
    if not d:
        return []
    out = []
    for m in (d.get("img_meta") or []):
        data = m.get("data")
        if data and isinstance(data, str) and data.startswith("data:"):
            out.append({"src": data, "host": m.get("host", ""), "title": (m.get("title") or "")[:90]})
        if len(out) >= limit:
            break
    return out


def _catalog_sig(roots, prefix: str):
    cse_p = _p_cse(prefix)
    parts = [cse_p, _file_sig(cse_p) if cse_p else None]
    for r in roots:
        parts.append(_file_sig(os.path.join(r, f"{prefix}_gallery.txt")))
        parts.append(_file_sig(os.path.join(r, f"{prefix}_gallery_imgs")))
        idir = os.path.join(r, f"{prefix}_images", "google")
        isig = _file_sig(idir)
        parts.append(isig)
        if isig is not None:
            try:
                parts.append(tuple((q, _file_sig(os.path.join(idir, q))) for q in sorted(os.listdir(idir))))
            except OSError:
                pass
        parts.append(_file_sig(os.path.join(r, f"{prefix}_images")))
        parts.append(_file_sig(os.path.join(r, f"{prefix}_images_cse")))
    return tuple(parts)


def build_catalog(assets_dir: str, prefix: str) -> dict:
    """Index the campaign's visual evidence: per-domain gallery screenshots, CSE image thumbnails
    (base64 `gimages` from cse.json = the real Google-indexed leak images), CSE result-page grid
    captures, and the synthetic 'leak index' link cards. Repo-root-relative paths serve via /asset
    (path-jailed); gimages are self-contained.

    Artifacts get SPLIT across locations mid-run: phase-1 outputs (_images: grids + linkcards, cse)
    land at the repo ROOT, while phase-2 `_out` writes (_gallery_imgs, triage) go to campaigns/<base>/
    once that dir exists — which also flips _assets_dir_for() to the campaign dir. Indexing a single
    dir would then silently drop the grids + link cards from the live view, so scan BOTH roots and
    dedupe by filename."""
    base = os.path.basename(prefix)
    roots = []
    for r in (assets_dir, HERE, os.path.join(HERE, "campaigns", base)):
        if r and os.path.isdir(r) and r not in roots:
            roots.append(r)
    if not roots:
        return {"gallery": [], "cse": [], "grids": [], "linkcards": [],
                "gimages": _load_cse_thumbs(prefix)}
    ckey = (tuple(roots), prefix, _catalog_sig(roots, prefix))
    hit = _lru_get(_CAT_CACHE, ckey)
    if hit is not None:
        return hit
    cat = {"gallery": [], "cse": [], "grids": [], "linkcards": [],
           "gimages": _load_cse_thumbs(prefix)}

    # per-domain page screenshots — gallery.txt maps some to a host; rest via dash rule
    dommap = {}
    for r in roots:
        gfile = os.path.join(r, f"{prefix}_gallery.txt")
        if os.path.exists(gfile):
            with open(gfile, encoding="utf-8") as fh:
                for ln in fh:
                    if "|" in ln:
                        p, dom = ln.rstrip("\n").split("|", 1)
                        if dom.strip():
                            dommap.setdefault(os.path.basename(p), dom.strip())

    seen_gal, seen_cse, seen_grid, seen_lc = set(), set(), set(), set()
    for r in roots:
        gdir = os.path.join(r, f"{prefix}_gallery_imgs")
        if os.path.isdir(gdir):
            for fn in sorted(os.listdir(gdir)):
                if fn.lower().endswith(IMGX) and fn not in seen_gal:
                    seen_gal.add(fn)
                    dom = dommap.get(fn) or _dash_to_domain(os.path.splitext(fn)[0])
                    cat["gallery"].append({"domain": dom, "src": _rel(os.path.join(gdir, fn))})

        # CSE image-search thumbnails (real Google Images results per query variant)
        idir = os.path.join(r, f"{prefix}_images", "google")
        if os.path.isdir(idir):
            for q in sorted(os.listdir(idir)):
                qd = os.path.join(idir, q)
                if os.path.isdir(qd):
                    for fn in sorted(os.listdir(qd)):
                        key = f"{q}/{fn}"
                        if fn.lower().endswith(IMGX) and key not in seen_cse:
                            seen_cse.add(key)
                            cat["cse"].append({"query": q.replace("-", " "),
                                               "src": _rel(os.path.join(qd, fn))})

        # CSE result-page grid captures — _images = browser capture, _images_cse = synthetic/CSE.
        # linkcard_*.png = the synthetic 'leak index' link screenshots (build_linkcards.py).
        for sub, tag in ((f"{prefix}_images", "capture"), (f"{prefix}_images_cse", "synthetic")):
            d = os.path.join(r, sub)
            if os.path.isdir(d):
                for fn in sorted(os.listdir(d)):
                    if not fn.lower().endswith((".png", ".jpg")):
                        continue
                    if fn.startswith("google_images") and fn not in seen_grid:
                        seen_grid.add(fn)
                        cat["grids"].append({"src": _rel(os.path.join(d, fn)), "tag": tag})
                    elif fn.startswith("linkcard") and fn not in seen_lc:
                        seen_lc.add(fn)
                        cat["linkcards"].append({"src": _rel(os.path.join(d, fn))})
    _lru_put(_CAT_CACHE, ckey, cat, cap=32)
    return cat


# ── deep-report bridge (parity with public_app.py /s/<slug> share) ────────────
PER_DOMAIN_LINKS = int(os.environ.get("PER_DOMAIN_LINKS", "0"))   # max URLs kept per site (0 = unlimited)
LINKS_CAP = int(os.environ.get("LINKS_CAP", "0"))                # hard ceiling on grouped URLs (0 = unlimited)


def price_for(n, lo_n=150, lo_p=250, hi_n=20000, hi_p=2500, cap=500):
    """One-time takedown quote scaled to the confirmed-leak count — identical slope to
    public_app/make_report (150 leaks -> €250 … 20000 -> €2500, rounded to €10), but the
    payable quote is capped at €500 (floor stays €250)."""
    if n <= lo_n:
        return lo_p
    val = hi_p if n >= hi_n else int(round((lo_p + (n - lo_n) * (hi_p - lo_p) / (hi_n - lo_n)) / 10.0) * 10)
    return min(cap, val)


def monthly_for(quote, lo_q=250, hi_q=500, lo_m=200, hi_m=250):
    """Recurring monthly monitoring fee (€200–€250), placed on its band to match where the
    one-time quote sits on its €250–€500 band (so it maxes when the quote caps at €500)."""
    if quote <= lo_q:
        return lo_m
    if quote >= hi_q:
        return hi_m
    return int(round((lo_m + (quote - lo_q) * (hi_m - lo_m) / (hi_q - lo_q)) / 10.0) * 10)


def _registrable(host: str) -> str:
    """Coarse registrable domain (last two labels) — enough for the sites-affected counts."""
    parts = [p for p in (host or "").strip().lower().lstrip(".").split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def _p_cse(prefix: str) -> str:
    """Path to {prefix}.cse.json (repo root or campaigns/<base>/) if it exists yet, else ''. Used to
    surface the Google-CSE evidence the moment the CSE step finishes — before any crawl checkpoint."""
    if not prefix:
        return ""
    base = os.path.basename(prefix)
    for cand in (os.path.join(HERE, f"{prefix}.cse.json"),
                 os.path.join(HERE, "campaigns", base, f"{base}.cse.json")):
        if os.path.exists(cand):
            return cand
    return ""


def _cse_json(prefix: str) -> dict:
    """Load the campaign's Google-CSE bridge ({prefix}.cse.json at the repo root or in
    campaigns/<base>/) → {cse_sites, top_leaks, google_total, img_meta, images}. This is what
    feeds the 'Google search results' grids + the 'Also all over Google' breakdown. Never raises."""
    out = {"cse_sites": [], "top_leaks": [], "google_total": 0, "img_meta": [], "images": []}
    d = _load_cse_raw(prefix)
    if not d:
        return out
    out["cse_sites"] = [{"domain": s.get("domain"), "url": s.get("url", ""),
                         "occ": s.get("occ", 0)}
                        for s in (d.get("sites") or []) if s.get("domain")][:60]
    out["top_leaks"] = [u for u in (d.get("top_leaks") or []) if u][:14]
    out["google_total"] = d.get("google_total") or 0
    out["img_meta"] = (d.get("img_meta") or [])[:14]
    out["images"] = (d.get("images") or [])[:18]
    return out


def _mega_path(prefix: str) -> str:
    return os.path.join(HERE, f"{prefix}.mega.json")


def _load_mega_cached(prefix: str) -> list:
    if not prefix:
        return []
    path = _mega_path(prefix)
    sig = _file_sig(path)
    if sig is None:
        return []
    key = (path, sig)
    hit = _lru_get(_MEGA_CACHE, key)
    if hit is not None:
        return list(hit)
    packs = mega_packs.load(path)
    _lru_put(_MEGA_CACHE, key, list(packs), cap=32)
    return list(packs)


def _find_mega(prefix: str, names, log=lambda line: None, wanted=lambda: True) -> None:
    """Search the Mega pack indexes and keep the result next to the scan's other files."""
    packs, failed = mega_packs.search(names)
    if failed:
        log(f"  ↳ Mega folders: no answer from {', '.join(failed)}")
    log(f"  ↳ Mega folders: {len(packs)} found")
    if wanted() and (packs or not failed):
        try:
            mega_packs.save(_mega_path(prefix), packs)
        except OSError as e:
            log(f"  ↳ Mega folders not saved ({e})")


def _assets_dir_for(prefix: str) -> str:
    d = os.path.join(HERE, "campaigns", os.path.basename(prefix))
    return d if os.path.isdir(d) else HERE


def _augment_report(rep: dict, prefix: str) -> dict:
    """Fold the Google-CSE breakdown + derived headline stats into a report dict (used for both
    the final export report and the live-crawl report), so the deep 'Google search results' and
    'Also all over Google' sections + the takedown quote render from real data."""
    mega_packs.fold(rep, _load_mega_cached(prefix))
    cse = _cse_json(prefix)
    rep["cse_sites"] = cse["cse_sites"]
    rep["top_leaks"] = cse["top_leaks"]
    rep["google_total"] = cse["google_total"]
    rep["handle"] = (rep.get("aliases") or
                     [os.path.basename(prefix).replace("webscan_", "")])[0]
    host_reg = {_registrable(d["domain"]) for d in rep.get("domains", []) if d.get("domain")}
    cse_reg = {_registrable(s["domain"]) for s in cse["cse_sites"] if s.get("domain")}
    rep["n_hosting"] = len(host_reg)
    rep["n_sites"] = len(host_reg | cse_reg) or len(host_reg)
    rep["quote"] = price_for(rep.get("likely") or rep.get("total") or 0)
    rep["monthly"] = monthly_for(rep["quote"])
    return rep


def _clone_rep(rep: dict) -> dict:
    out = dict(rep)
    out["domains"] = [dict(d) for d in (rep.get("domains") or ())]
    out["by_domain"] = {k: list(v) for k, v in (rep.get("by_domain") or {}).items()}
    return out


def build_report(assets_dir: str, prefix: str) -> dict:
    """Load the REAL leak data into a report model (matches the make_report.py headline):
    the DMCA export metadata.jsonl (LIKELY/POSSIBLE buckets) is authoritative for counts and the
    grouped link list; the clean crawl adds page counts; direct_media_urls*.txt gives the media #.
    Returns totals + per-domain counts + links grouped by domain + the Google-CSE breakdown."""
    exdir = os.path.join(HERE, "exports", f"{prefix}_latest")
    meta = os.path.join(exdir, "metadata.jsonl")
    cp = None
    for name in (f"{prefix}.crawl.clean.json", f"{prefix}.crawl.json"):
        cand = os.path.join(assets_dir, name)
        if os.path.exists(cand):
            cp = cand
            break
    cp = cp or _newest_crawl(prefix)
    cse_p = _p_cse(prefix)
    base = os.path.basename(prefix)
    rkey = (
        assets_dir, prefix, PER_DOMAIN_LINKS, LINKS_CAP,
        _file_sig(meta), _file_sig(exdir), cp, _file_sig(cp) if cp else None,
        cse_p, _file_sig(cse_p) if cse_p else None,
        _file_sig(_mega_path(prefix)),
        _file_sig(_real_aliases_path(prefix)),
        _file_sig(os.path.join(HERE, "campaigns", base, f"{base}.real_aliases.txt")),
        _file_sig(os.path.join(assets_dir, f"{prefix}-aliases.txt")),
        _file_sig(os.path.join(exdir, f"{prefix}-aliases.txt")),
    )
    hit = _lru_get(_REP_CACHE, rkey)
    if hit is not None:
        return _clone_rep(hit)
    rep = {"likely": 0, "possible": 0, "total": 0, "pages": 0, "direct_media": 0,
           "domains": [], "by_domain": {}, "aliases": []}
    dom_counts, dom_likely, by_domain = {}, {}, {}
    by_dom_total = 0
    per_dom_cap = PER_DOMAIN_LINKS
    links_cap = LINKS_CAP
    if os.path.exists(meta):
        jloads = json.loads
        kof = kind_of
        with open(meta, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    r = jloads(ln)
                except Exception:
                    continue
                dom = r.get("domain", "?")
                url = r.get("url", "")
                if not url:
                    continue
                bucket = r.get("bucket", "")
                dom_counts[dom] = dom_counts.get(dom, 0) + 1
                if bucket == "LIKELY":
                    rep["likely"] += 1
                    dom_likely[dom] = dom_likely.get(dom, 0) + 1
                elif bucket == "POSSIBLE":
                    rep["possible"] += 1
                lst = by_domain.get(dom)
                if lst is None:
                    lst = []
                    by_domain[dom] = lst
                if (per_dom_cap <= 0 or len(lst) < per_dom_cap) and \
                   (links_cap <= 0 or by_dom_total < links_cap):
                    lst.append({"url": url, "kind": kof(url), "bucket": bucket})
                    by_dom_total += 1
    rep["total"] = rep["likely"] + rep["possible"]
    # direct media URL count (headline stat)
    if os.path.isdir(exdir):
        for fn in os.listdir(exdir):
            if fn.startswith("direct_media_urls") and fn.endswith(".txt"):
                try:
                    with open(os.path.join(exdir, fn), encoding="utf-8") as fh:
                        rep["direct_media"] += sum(1 for l in fh if l.strip() and not l.startswith("#"))
                except OSError:
                    pass
    if cp and os.path.exists(cp):
        rep["pages"] = sum(len(r["pages"]) for r in load_crawl(cp))
    # aliases (hero chips): the CLEAN real-username list (all of it) is preferred; only fall back to
    # the combinatorial {prefix}-aliases.txt (capped) when no clean list was persisted.
    rep["aliases"] = _real_aliases_for(prefix)
    if not rep["aliases"]:
        for cand in (os.path.join(assets_dir, f"{prefix}-aliases.txt"),
                     os.path.join(exdir, f"{prefix}-aliases.txt")):
            if os.path.exists(cand):
                with open(cand, encoding="utf-8") as fh:
                    rep["aliases"] = [l.strip() for l in fh if l.strip()][:10]
                break
    rep["domains"] = [{"domain": d, "n": dom_counts[d], "likely": dom_likely.get(d, 0)}
                      for d in sorted(dom_counts, key=lambda x: -dom_counts[x])]
    rep["by_domain"] = by_domain
    _augment_report(rep, prefix)
    _lru_put(_REP_CACHE, rkey, rep, cap=16)
    return _clone_rep(rep)


def _empty_report(aliases=None) -> dict:
    return {"likely": 0, "possible": 0, "total": 0, "pages": 0, "direct_media": 0,
            "domains": [], "by_domain": {}, "aliases": aliases or [], "phase": "idle",
            "cse_sites": [], "top_leaks": [], "google_total": 0,
            "mega": [], "handle": (aliases or [""])[0], "n_hosting": 0, "n_sites": 0, "quote": 0}


def _newest_crawl(prefix: str):
    """Newest crawl checkpoint for a prefix (root or campaigns/<prefix>), clean preferred."""
    cands = []
    bn = os.path.basename(prefix)                       # root files carry the folder; campaign copies don't
    for root, pfx in ((HERE, prefix), (os.path.join(HERE, "campaigns", bn), bn)):
        for name in (f"{pfx}.crawl.clean.json", f"{pfx}.crawl.json"):
            p = os.path.join(root, name)
            if os.path.exists(p):
                cands.append(p)
    return max(cands, key=os.path.getmtime) if cands else None


def _norm_media(u: str) -> str:
    """Normalize a media URL for de-duplication: drop scheme, querystring, and trailing slash,
    lowercase the host. A leaked file mirrored under http/https or with tracking params is ONE
    leak, not several — this is the dedup the raw crawl doesn't do."""
    s = (u or "").split("?", 1)[0].split("#", 1)[0]
    s = s.split("://", 1)[-1].rstrip("/").lower()
    return s


def _report_from_crawl(cp: str, aliases=None) -> dict:
    """Preliminary report built from the GROWING crawl checkpoint — counts/domains/links fill in
    live as a scan runs (before the DMCA export exists). All provisionally LIKELY.

    HEADLINE ('total'/'likely') = de-duplicated MEDIA files + the handle-bearing PAGES that host
    them on confirmed sites — i.e. every distinct infringing URL, which is the takedown-actionable
    count and the LARGE number the client sees. 'direct_media' stays the media-only subset (the
    conservative "confirmed copies of the actual content" figure competitors report), and the live
    wall/generated screenshots stay MEDIA-only + filtered so only real leaked images ever show.

    Media is run through the SAME real-leak filter the wall uses (_wall_keep_media): SEO-spam /
    face-search domains blocked, chrome/icon/thumbnail junk dropped, catch-all other-creator domains
    removed, and every file de-duplicated on its base image id (so 4 WordPress sizes of one photo
    count once). Pages are counted ONLY on domains that survived that filter (confirmed hosting), so
    junk/tube domains inflate neither the media nor the page tally. That keeps the split honest: a big
    'infringing URLs' headline the client can defend, backed by a clean media subset and clean wall."""
    ckey = (cp, _file_sig(cp), tuple(aliases or ()), PER_DOMAIN_LINKS)
    hit = _lru_get(_CRAWL_REP_CACHE, ckey)
    if hit is not None:
        return _clone_rep(hit)
    rep = _empty_report(aliases)
    rep["phase"] = "scanning"
    tokens = {t for t in (_slug_tokens(a) for a in (aliases or [])) if len(t) >= 4}
    total = pages = 0
    doms, by_domain = [], {}
    seen, pseen = set(), set()
    for r in sorted(load_crawl(cp), key=lambda x: -len(x.get("media", []))):
        pg = r["pages"]
        # real-leak filter + global de-dup on the base image id → unique leaked files only
        m = []
        for u in _wall_keep_media(r, tokens):
            k = _base_image_id(u)
            if not k or k in seen:
                continue
            seen.add(k)
            m.append(u)
        if not m:
            continue                                   # page-only / junk / other-creator hit
        mn = len(m)
        pn = 0
        pageurls = []
        if not _HAVE_CLEAN or any(_fast_carries_handle(u, tokens) for u in m):
            has_loc = _dom_has_locales(r["domain"])
            for p in pg:
                vs = ([p] + _locale_variants(p)) if has_loc else (p,)
                for v in vs:
                    if v and v not in pseen:
                        pseen.add(v)
                        pn += 1
                        pageurls.append(v)
        n = mn + pn
        doms.append({"domain": r["domain"], "n": n, "likely": n})
        total += mn
        pages += pn
        cap = PER_DOMAIN_LINKS if PER_DOMAIN_LINKS > 0 else 800
        ents = ([{"url": u, "kind": "page", "bucket": "LIKELY"} for u in pageurls[:cap]])
        if len(ents) < cap:
            ents.extend({"url": u, "kind": kind_of(u), "bucket": "LIKELY"} for u in m[:cap - len(ents)])
        by_domain[r["domain"]] = ents
    combined = total + pages
    doms.sort(key=lambda d: -d["n"])
    rep.update({"likely": combined, "total": combined, "pages": pages, "direct_media": total,
                "domains": doms, "by_domain": by_domain})
    _lru_put(_CRAWL_REP_CACHE, ckey, rep, cap=16)
    return _clone_rep(rep)


def _real_aliases_path(prefix: str) -> str:
    """Stable file holding the CLEAN real usernames for a prefix (survives the scratch wipe)."""
    return os.path.join(HERE, f"{prefix}.real_aliases.txt")


def _write_real_aliases(prefix: str, names) -> None:
    """Persist the clean real-username list so every later report (final export, rebuilt-from-disk)
    can show ALL the actual usernames as chips, not just the handle or the combinatorial variants."""
    clean = list(dict.fromkeys(n.strip() for n in (names or []) if n and n.strip()))
    if not clean:
        return
    tmp = ""
    try:
        path = _real_aliases_path(prefix)
        os.makedirs(os.path.dirname(path) or HERE, exist_ok=True)
        tmp = f"{path}.tmp.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(clean) + "\n")
        os.replace(tmp, path)
    except OSError:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _real_aliases_for(prefix: str) -> list:
    """The CLEAN real usernames (handle + user + title-harvested) written at scan start — preferred
    for report chips over the pipeline's combinatorial {prefix}-aliases.txt expansion."""
    base = os.path.basename(prefix)
    for cand in (_real_aliases_path(prefix),
                 os.path.join(HERE, "campaigns", base, f"{base}.real_aliases.txt")):
        try:
            with open(cand, encoding="utf-8") as fh:
                return [l.strip() for l in fh if l.strip()][:40]
        except OSError:
            continue
    return []


def _aliases_for(prefix: str) -> list:
    """The handle + aliases the pipeline wrote to {prefix}-aliases.txt (repo root or campaigns/),
    so a report opened by prefix / rebuilt from disk names the creator instead of the webscan_ hash.
    Prefers the CLEAN real-username list; falls back to the combinatorial alias file (capped)."""
    real = _real_aliases_for(prefix)
    if real:
        return real
    base = os.path.basename(prefix)
    for cand in (os.path.join(HERE, f"{prefix}-aliases.txt"),
                 os.path.join(HERE, "campaigns", base, f"{base}-aliases.txt")):
        try:
            with open(cand, encoding="utf-8") as fh:
                return [l.strip() for l in fh if l.strip()][:10]
        except OSError:
            continue
    return []


def build_report_live(assets_dir: str, prefix: str, scan=None) -> dict:
    """The report the site shows, resolved to the RICHEST source for the handle:
      · a scan actively running under this prefix → the GROWING crawl checkpoint (numbers climb
        live), with the resolved campaign's Google-CSE evidence folded in;
      · otherwise the full DMCA export (real campaign preferred over the webscan scratch subset);
      · otherwise the growing crawl / an empty 0-state prompting a scan.
    `scan` is this session's ScanJob (or None) — used for the running flag + handle chips.
    All branches carry the deep 'Google search results' + 'Also all over Google' fields."""
    handle = (scan.handle if scan else "") or ""
    if not prefix:
        return _empty_report()
    # Handle/alias chips: show ALL the real usernames — the live scan's full harvested list first
    # (handle + title-harvested aliases), else the clean list persisted to disk, else just the handle.
    # (_aliases_for itself now prefers the clean real-username file over the combinatorial expansion.)
    al = ((list(scan.aliases) if scan and getattr(scan, "aliases", None) else None)
          or _aliases_for(prefix)
          or ([handle] if handle else None) or None)
    running = bool(scan and scan.running and scan.prefix == prefix)
    adir = _assets_dir_for(prefix)
    cp = _newest_crawl(prefix)
    meta = os.path.join(HERE, "exports", f"{prefix}_latest", "metadata.jsonl")
    is_scan = os.path.basename(prefix).startswith("webscan_")
    # A live scan is driven by ITS OWN growing crawl checkpoint: real leaks stream in and the count
    # climbs as the crawler finds them. We NEVER fall back to a different campaign's cached export —
    # that was the "reuse old data" bug. Once the scan is DONE and its own export exists, we switch
    # to that export: with locale-mirror expansion it is now the FULLER "every removable URL" view
    # (~18k) — the post-clean crawl branch below dedups to the ~6k media+pages subset, which used to
    # be the bigger of the two but no longer is. (build_report reads THIS prefix's export only, so
    # the no-cross-campaign-reuse guarantee holds.)
    if cp and running:
        rep = _report_from_crawl(cp, aliases=al)
        _augment_report(rep, prefix)
        rep["phase"] = "scanning"
        return rep
    if cp and is_scan and not os.path.exists(meta):
        rep = _report_from_crawl(cp, aliases=al)     # done webscan_ scan but export missing → crawl
        _augment_report(rep, prefix)
        rep["phase"] = "done"
        return rep
    # PRE-CRAWL (phase 1): the CSE step finishes while the presence scan is still running, before any
    # crawl checkpoint exists. Surface the Google-CSE evidence NOW so the 'top leak results' (Google
    # search links + evidence images) show BEFORE the deep crawl starts streaming — then the crawl
    # branch above takes over and the counts climb.
    if running:
        # A running scan is ALWAYS in the "scanning" phase — even before the first crawl checkpoint or
        # cse.json exists. This closes the early dead-window where _empty_report returned phase="idle",
        # which made the producer's `rep.phase=='scanning'` gate fail and suppressed media streaming
        # until the first artifact landed. _augment_report folds in CSE evidence if/when it's there.
        rep = _empty_report(al)
        _augment_report(rep, prefix)
        rep["phase"] = "scanning"
        return rep
    # Opened to VIEW an existing campaign (REPORT_PREFIX=<slug>) → its classified DMCA export.
    if os.path.exists(meta):
        rep = build_report(adir, prefix)
        rep["phase"] = "done"
        return rep
    if cp:                                       # a crawl exists but no export → show the crawl
        rep = _report_from_crawl(cp, aliases=al)
        _augment_report(rep, prefix)
        rep["phase"] = "done"
        return rep
    rep = _empty_report(al)
    if _load_mega_cached(prefix):      # the crawl found nothing, the pack indexes did
        _augment_report(rep, prefix)
        rep["phase"] = "done"
    return rep


def send_links_mail(to_addr: str, prefix: str, bucket: str = "LIKELY") -> str:
    """Email the detected leak links to `to_addr` via SMTP (Namecheap Private Email in .env).
    Returns '' on success or an error string."""
    import smtplib
    import ssl
    from email.message import EmailMessage
    host = os.environ.get("SMTP_HOST", "")
    port = int(os.environ.get("SMTP_PORT", "465") or 465)
    user = os.environ.get("SMTP_USER", "")
    pwd = os.environ.get("SMTP_PASSWORD", "")
    frm = os.environ.get("SMTP_FROM_EMAIL", user)
    frn = os.environ.get("SMTP_FROM_NAME", "Leak report")
    if not (host and user and pwd):
        return "email not configured on this host"
    links = full_links(prefix, bucket)
    if not links:
        return "no links to send yet"
    body = (f"Detected leak links for {prefix or 'scan'} ({bucket or 'ALL'}, {len(links)}):\n\n"
            + "\n".join(links) + "\n")
    msg = EmailMessage()
    msg["Subject"] = f"Leak links — {prefix or 'scan'} ({len(links)} {bucket or 'ALL'})"
    msg["From"] = f"{frn} <{frm}>"
    msg["To"] = to_addr
    msg.set_content(f"{len(links)} links attached as collected_leak_links.txt.\n")
    msg.add_attachment(body.encode("utf-8"), maintype="text", subtype="plain",
                       filename="collected_leak_links.txt")
    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
                s.login(user, pwd)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.starttls(context=ctx)
                s.login(user, pwd)
                s.send_message(msg)
        return ""
    except Exception as e:
        return f"send failed: {e}"


def _crawl_media_links(cp: str, tokens: set = None, include_pages: bool = True) -> list:
    tokens = tokens or set()
    lkey = (cp, _file_sig(cp), frozenset(tokens), include_pages)
    hit = _lru_get(_LINKS_CACHE, lkey)
    if hit is not None:
        return hit
    out, seen, pseen = [], set(), set()
    for r in load_crawl(cp):
        keep = _wall_keep_media(r, tokens)
        for u in keep:
            k = _base_image_id(u)
            if k and k not in seen:
                seen.add(k)
                out.append(u)
        confirmed = bool(keep) and (
            not _HAVE_CLEAN or any(_fast_carries_handle(u, tokens) for u in keep))
        if include_pages and confirmed:
            has_loc = _dom_has_locales(r.get("domain", ""))
            for p in (r.get("pages") or []):
                vs = ([p] + _locale_variants(p)) if has_loc else (p,)
                for v in vs:
                    if v and v not in pseen:
                        pseen.add(v)
                        out.append(v)
    _lru_put(_LINKS_CACHE, lkey, out, cap=16)
    return out


def _raw_crawl(prefix: str):
    """The UN-cleaned {prefix}.crawl.json (truly raw — before clean_crawl stripped other-creator /
    trap URLs), root or campaigns/<prefix>/. Used for the RAW side of the de-dup diff."""
    bn = os.path.basename(prefix)                       # root file carries the folder; campaign copy doesn't
    for root, pfx in ((HERE, prefix), (os.path.join(HERE, "campaigns", bn), bn)):
        p = os.path.join(root, f"{pfx}.crawl.json")
        if os.path.exists(p):
            return p
    return _newest_crawl(prefix)


def full_links(prefix: str, bucket: str = "") -> list:
    """The detected leak URLs (_scan_links) + the Mega pack pages."""
    links = _scan_links(prefix, bucket)
    have = set(links)
    return links + ([p["url"] for p in _load_mega_cached(prefix) if p["url"] not in have]
                    if prefix and bucket != "POSSIBLE" else [])


def _scan_links(prefix: str, bucket: str = "") -> list:
    """Every detected leak URL for copy-all / download / mail. A webscan / live scan is driven by its
    crawl, so it returns the de-duped MEDIA files PLUS every handle-bearing gallery PAGE (and each
    page's locale mirrors) on confirmed-hosting sites — the full takedown-actionable URL set, matching
    the report's headline count. A real campaign uses its classified DMCA export instead."""
    is_scan = os.path.basename(prefix).startswith("webscan_")
    cp = _newest_crawl(prefix)
    tokens = _handle_tokens(prefix)
    meta = os.path.join(HERE, "exports", f"{prefix}_latest", "metadata.jsonl")
    # webscan / live scan → the crawl's de-duped media + confirmed-host pages & their locale mirrors
    if is_scan and cp and bucket != "POSSIBLE":
        return _crawl_media_links(cp, tokens)
    if os.path.exists(meta):
        out = []
        with open(meta, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    r = json.loads(ln)
                except Exception:
                    continue
                u = r.get("url", "")
                if u and (not bucket or r.get("bucket") == bucket):
                    out.append(u)
        return out
    if cp and bucket != "POSSIBLE":
        return _crawl_media_links(cp, tokens)
    return []


def dedup_diff_lines(prefix: str) -> list:
    """Verification aid: KEPT vs RAW so you can diff them and confirm no real leak was lost.
    KEPT = the exact de-duplicated leaked-file links the report page shows (full_links). RAW = every
    URL the crawl ORIGINALLY surfaced (the un-cleaned {prefix}.crawl.json — media AND pages, nothing
    dropped). Diff the two to see exactly what clean + de-dup removed (other-creator media on shared
    aggregators, responsive-size / mirror variants, trap pages) and check every removal is correct."""
    raw_cp = _raw_crawl(prefix) if prefix else None
    raw = [u for r in (load_crawl(raw_cp) if raw_cp else [])
           for u in (r.get("media") or []) + (r.get("pages") or [])]
    kept = full_links(prefix) if prefix else []
    return ([f"# === KEPT ({len(kept)}) — the de-duplicated leaked-file links the report shows ==="] + kept
            + ["", f"# === RAW ({len(raw)}) — every URL the crawl first found (media + pages, pre-clean) ==="]
            + raw)


CTYPE = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
         ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif"}

try:
    from PIL import Image as _PILImage, features as _PILFeatures
    _HAVE_PIL = True
    _HAVE_WEBP = bool(_PILFeatures.check("webp"))
except Exception:
    _HAVE_PIL = False
    _HAVE_WEBP = False

_thumb_cache: "collections.OrderedDict" = collections.OrderedDict()
_thumb_lock = threading.Lock()
_thumb_inflight: dict = {}
_disk_prune_lock = threading.Lock()
_THUMB_CACHE_CAP = 512
_THUMB_CACHE_MAX_BYTES = 16 * 1024 * 1024
_CACHE_ITEM_MAX_BYTES = 1 * 1024 * 1024
_DISK_THUMB_MAX_FILES = 512
_DISK_THUMB_MAX_BYTES = 32 * 1024 * 1024


def _bytes_cache_put(cache: "collections.OrderedDict", key, val, cap: int, max_bytes: int) -> None:
    body = val[1] if val else None
    if not body or len(body) > min(_CACHE_ITEM_MAX_BYTES, max_bytes):
        return
    cache[key] = val
    cache.move_to_end(key)
    total = sum(len(v[1]) for v in cache.values() if v and v[1])
    while len(cache) > cap or total > max_bytes:
        _, old = cache.popitem(last=False)
        if old and old[1]:
            total -= len(old[1])


def _resize_thumb_im(im, width: int):
    w0, h0 = im.size
    scale = min(1.0, width / max(1, w0))
    tw = max(1, round(w0 * scale))
    th = max(1, round(h0 * scale))
    if im.format == "JPEG" and scale < 1.0:
        im.draft("RGB", (tw, th))
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    w, h = im.size
    if w > tw or h > th:
        im = im.resize((tw, th), _PILImage.BILINEAR, reducing_gap=2.0)
    return im


def _disk_thumb_dir() -> str:
    return os.path.join(HERE, ".live_sessions", ".thumb_cache")


def _disk_thumb_path(full: str, sig, width: int, fmt: str) -> str:
    h = hashlib.sha256(f"{full}|{sig[0]}|{sig[1]}|{sig[2]}|{width}|{fmt}".encode("utf-8")).hexdigest()[:24]
    scan = re.search(r"webscan_[0-9a-z]+", full)          # lets _wipe_webscan_scratch find a deleted scan's thumbs
    return os.path.join(_disk_thumb_dir(), f"{scan[0] if scan else 'other'}-{h}.{fmt}")


def _valid_thumb_magic(data: bytes, fmt: str) -> bool:
    if len(data) < 12:
        return False
    if fmt == "webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP" and int.from_bytes(data[4:8], "little") + 8 <= len(data)
    return data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"


def _disk_thumb_get(full: str, sig, width: int, fmt: str):
    if sig is None:
        return None
    dpath = _disk_thumb_path(full, sig, width, fmt)
    try:
        with open(dpath, "rb") as fh:
            data = fh.read(_CACHE_ITEM_MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > _CACHE_ITEM_MAX_BYTES or not _valid_thumb_magic(data, fmt):
        try:
            os.remove(dpath)
        except OSError:
            pass
        return None
    try:
        os.utime(dpath, None)
    except OSError:
        pass
    return ("image/webp" if fmt == "webp" else "image/jpeg"), data


def _disk_thumb_prune(cdir: str) -> None:
    if not _disk_prune_lock.acquire(blocking=False):
        return
    try:
        now = time.time()
        entries = []
        total = 0
        with os.scandir(cdir) as it:
            for e in it:
                try:
                    st = e.stat()
                except OSError:
                    continue
                if ".tmp." in e.name:
                    if now - st.st_mtime > 60:
                        try:
                            os.remove(e.path)
                        except OSError:
                            pass
                    continue
                if e.is_file():
                    entries.append((st.st_mtime_ns, st.st_size, e.path))
                    total += st.st_size
        if len(entries) <= _DISK_THUMB_MAX_FILES and total <= _DISK_THUMB_MAX_BYTES:
            return
        entries.sort()
        keep = len(entries)
        for _mt, sz, p in entries:
            if keep <= _DISK_THUMB_MAX_FILES and total <= _DISK_THUMB_MAX_BYTES:
                break
            try:
                os.remove(p)
                keep -= 1
                total -= sz
            except OSError:
                pass
    except OSError:
        pass
    finally:
        _disk_prune_lock.release()


def _disk_thumb_put(full: str, sig, width: int, fmt: str, data: bytes) -> None:
    if sig is None or not data or len(data) > min(_CACHE_ITEM_MAX_BYTES, _DISK_THUMB_MAX_BYTES):
        return
    cdir = _disk_thumb_dir()
    dpath = _disk_thumb_path(full, sig, width, fmt)
    tmp = f"{dpath}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        os.makedirs(cdir, exist_ok=True)
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dpath)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return
    _disk_thumb_prune(cdir)


def asset_bytes(full: str, ext: str, width: int, accept_webp: bool = False):
    """Return (content_type, bytes). With width>0 and Pillow present, downscale to `width`px
    and cache — the CSE grid PNGs are ~2.5 MB each, so serving a ~40 KB JPEG/WebP thumbnail instead
    is the single biggest speed win for the wall (57 MB of assets → a few MB)."""
    if not width or not _HAVE_PIL:
        with open(full, "rb") as fh:
            return CTYPE.get(ext, "application/octet-stream"), fh.read()
    use_webp = bool(accept_webp and _HAVE_WEBP)
    fmt = "webp" if use_webp else "jpeg"
    sig = _file_sig(full)
    key = (full, width, sig, fmt)
    with _thumb_lock:
        hit = _thumb_cache.get(key)
        if hit is not None:
            _thumb_cache.move_to_end(key)
            return hit
        box = _thumb_inflight.get(key)
        if box is None:
            box = [threading.Event(), None, None]
            _thumb_inflight[key] = box
            owner = True
        else:
            owner = False
    if not owner:
        box[0].wait(timeout=15)
        if box[2] is not None:
            raise box[2]
        if box[1] is not None:
            return box[1]
        with open(full, "rb") as fh:
            return CTYPE.get(ext, "application/octet-stream"), fh.read()

    res = None
    err = None
    try:
        dhit = _disk_thumb_get(full, sig, width, fmt)
        if dhit is not None:
            res = dhit
            with _thumb_lock:
                _bytes_cache_put(_thumb_cache, key, res, _THUMB_CACHE_CAP, _THUMB_CACHE_MAX_BYTES)
        else:
            encoded = False
            try:
                from io import BytesIO
                with _PILImage.open(full) as im:
                    im = _resize_thumb_im(im, width)
                    buf = BytesIO()
                    if use_webp:
                        im.save(buf, "WEBP", quality=68, method=2)
                        res = ("image/webp", buf.getvalue())
                    else:
                        im.save(buf, "JPEG", quality=72, optimize=True)
                        res = ("image/jpeg", buf.getvalue())
                    encoded = True
            except Exception:
                with open(full, "rb") as fh:
                    res = (CTYPE.get(ext, "application/octet-stream"), fh.read())
            if encoded and res and res[1]:
                _disk_thumb_put(full, sig, width, fmt, res[1])
                with _thumb_lock:
                    _bytes_cache_put(_thumb_cache, key, res, _THUMB_CACHE_CAP, _THUMB_CACHE_MAX_BYTES)
    except BaseException as exc:
        err = exc
    finally:
        box[1] = res
        box[2] = err
        with _thumb_lock:
            if _thumb_inflight.get(key) is box:
                _thumb_inflight.pop(key, None)
        box[0].set()
    if err is not None:
        raise err
    return res


# ── remote media proxy (live wall) ───────────────────────────────────────────
# A fresh scan has no local screenshots yet, so the live image wall is fed straight from the
# de-duplicated media URLs the crawl surfaces. We proxy + thumbnail them here: a browser UA
# sidesteps most hotlink blocks, Pillow downscales so the wall stays light, and a cache makes
# re-requests instant. Never raises — a dead URL just returns 404 and the client drops the tile.
_MEDIA_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
_media_cache: "collections.OrderedDict" = collections.OrderedDict()
_media_lock = threading.Lock()
_media_inflight: dict = {}
# url -> (retry_at, (ctype, raw body or None)): a dead image must not reach the leak site on every view
_media_failed: "collections.OrderedDict" = collections.OrderedDict()
_MEDIA_FAILED_CAP = 4000
_MEDIA_RETRY_SOON = 300          # 429 / 5xx / timeout / reset
_MEDIA_RETRY_LATE = 6 * 3600     # 403 / 404 / 410 / not an image / undecodable


def _media_fail_put(url: str, res, wait: float) -> None:
    with _media_lock:
        _media_failed[url] = (time.monotonic() + wait, res)
        _media_failed.move_to_end(url)
        total = sum(len(v[1][1] or b"") for v in _media_failed.values())
        while len(_media_failed) > _MEDIA_FAILED_CAP or total > _MEDIA_CACHE_MAX_BYTES:
            total -= len(_media_failed.popitem(last=False)[1][1][1] or b"")
_MEDIA_CACHE_CAP = 500
_MEDIA_CACHE_MAX_BYTES = 16 * 1024 * 1024
_MEDIA_MAX_BYTES = 10_000_000


def _encode_thumb_bytes(data: bytes, ctype: str, width: int, accept_webp: bool = False):
    """Return (ctype, bytes, ok_for_cache). Failed Pillow decodes fall back without caching."""
    if not width or not _HAVE_PIL:
        return ctype or "application/octet-stream", data, True
    use_webp = bool(accept_webp and _HAVE_WEBP)
    try:
        from io import BytesIO
        with _PILImage.open(BytesIO(data)) as im:
            if getattr(im, "is_animated", False):
                im.seek(0)
            im = _resize_thumb_im(im, width)
            buf = BytesIO()
            if use_webp:
                im.save(buf, "WEBP", quality=68, method=2)
                return "image/webp", buf.getvalue(), True
            im.save(buf, "JPEG", quality=72, optimize=True)
            return "image/jpeg", buf.getvalue(), True
    except Exception:
        return ctype or "application/octet-stream", data, False


def _thumb_from_bytes(data: bytes, ctype: str, width: int, accept_webp: bool = False):
    """Downscale raw image bytes to `width`px WebP/JPEG (or pass through if Pillow/width absent)."""
    ct, body, _ = _encode_thumb_bytes(data, ctype, width, accept_webp=accept_webp)
    return ct, body


def _blocked_media_host(host: str) -> bool:
    """SSRF guard: refuse loopback / private / link-local / reserved fetch targets."""
    import ipaddress
    import socket
    host = (host or "").strip().lower()
    if not host or host == "localhost":
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return True
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except Exception:
            return True
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return True
    return False


def _open_media(req, timeout: float):
    """urlopen that applies the SSRF guard to every redirect hop, not only the first URL."""
    import urllib.error
    import urllib.request
    from urllib.parse import urlparse

    class Guard(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, r, fp, code, msg, headers, newurl):
            u = urlparse(newurl)
            if u.scheme not in ("http", "https") or _blocked_media_host(u.hostname or ""):
                raise urllib.error.HTTPError(newurl, 403, "blocked redirect target", headers, fp)
            return super().redirect_request(r, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(Guard).open(req, timeout=timeout)


def fetch_remote_thumb(url: str, width: int, accept_webp: bool = False):
    """Fetch a remote image → (content_type, bytes), or (None, None) on any failure. Cached."""
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        return None, None
    from urllib.parse import urlparse
    if _blocked_media_host(urlparse(url).hostname or ""):
        return None, None
    use_webp = bool(accept_webp and _HAVE_WEBP)
    key = (url, width, "webp" if use_webp else "jpeg")
    with _media_lock:
        hit = _media_cache.get(key)
        if hit is not None:
            _media_cache.move_to_end(key)
            return hit
        dead = _media_failed.get(url)
        if dead is not None and time.monotonic() < dead[0]:
            return dead[1]
        box = _media_inflight.get(key)
        if box is None:
            box = [threading.Event(), (None, None)]
            _media_inflight[key] = box
            owner = True
        else:
            owner = False
    if not owner:
        box[0].wait()          # no timeout: the owner always sets it, and a slow image must not turn into a 404
        return box[1]

    import urllib.request
    res = (None, None)
    cacheable = False
    wait = _MEDIA_RETRY_LATE
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": _MEDIA_UA, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
            "Referer": "https://www.google.com/"})
        with _open_media(req, timeout=8) as r:
            ctype = (r.headers.get("Content-Type", "") or "").split(";")[0].strip().lower()
            data = r.read(_MEDIA_MAX_BYTES + 1)
        if len(data) <= _MEDIA_MAX_BYTES and (not ctype or ctype.startswith("image/")):
            ct, body, cacheable = _encode_thumb_bytes(data, ctype or "image/jpeg", width, accept_webp=use_webp)
            res = (ct, body)
    except Exception as e:
        res = (None, None)
        if getattr(e, "code", 0) not in (401, 403, 404, 410, 451):
            wait = _MEDIA_RETRY_SOON
    finally:
        box[1] = res
        if not (cacheable and res[1]):
            _media_fail_put(url, res, wait)
        with _media_lock:
            if cacheable and res[1]:
                _bytes_cache_put(_media_cache, key, res, _MEDIA_CACHE_CAP, _MEDIA_CACHE_MAX_BYTES)
                _media_failed.pop(url, None)
            if _media_inflight.get(key) is box:
                _media_inflight.pop(key, None)
        box[0].set()
    return res


_crawl_cache: "collections.OrderedDict" = collections.OrderedDict()  # path -> (mtime, parsed records)
_crawl_cache_lock = threading.Lock()


def load_crawl(path: str):
    """Return list of {domain, media:[...], pages:[...]} from a crawl.json (or []). Cached by mtime:
    during a scan the report build + the media streamer both read the (large, growing) crawl every
    poll — re-parsing it twice a second saturates the GIL and makes everything (incl. the chat) lag.
    We parse only when the file actually changes; the returned list is READ-ONLY for callers."""
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return []
    with _crawl_cache_lock:
        hit = _crawl_cache.get(path)
        if hit and hit[0] == mt:
            _crawl_cache.move_to_end(path)
            return hit[1]
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception:
        return hit[1] if hit else []
    if not isinstance(d, list):
        return hit[1] if hit else []
    out = []
    for r in d:
        if not isinstance(r, dict):
            continue
        out.append({
            "domain": r.get("domain", "?"),
            "media": [m for m in (r.get("media") or []) if isinstance(m, str)],
            "pages": [p for p in (r.get("pages") or []) if isinstance(p, str)],
        })
    with _crawl_cache_lock:
        _crawl_cache[path] = (mt, out)
        _crawl_cache.move_to_end(path)
        while len(_crawl_cache) > 8:
            _crawl_cache.popitem(last=False)
    return out


def _preview_by_domain(by_domain: dict, domains: list, per_dom: int = 4) -> dict:
    """Representative preview links for the top 50 domains in original order (always keeping
    the first page, image, and non-page link) while /api/domain-links serves full lists."""
    out = {}
    for d in (domains or ())[:50]:
        dom = d.get("domain")
        if not dom:
            continue
        links = by_domain.get(dom) or ()
        idx = [next((i for i, it in enumerate(links) if ok(it.get("kind"))), None)
               for ok in (lambda k: k == "page", lambda k: k == "image", lambda k: k != "page")]
        want = {i for i in idx if i is not None}
        for i in range(len(links)):
            if len(want) >= per_dom:
                break
            want.add(i)
        out[dom] = [links[i] for i in sorted(want)]
    return out


_REPLAY_IMG_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)(?:\?|$)", re.I)


def _replay_media_items(by_domain: dict, domains: list, limit: int = 2000, batch: int = 12) -> list:
    """Balanced up-to-limit [domain, url] crawled image list for report-open wall/panel replay.
    Emits per-domain batches of `batch` (= SS_PER) so each site fills its panel before topping up."""
    if not by_domain or limit <= 0:
        return []
    order = []
    seen_dom = set()
    for d in domains or ():
        dom = d.get("domain") if isinstance(d, dict) else None
        if dom and dom in by_domain and dom not in seen_dom:
            seen_dom.add(dom)
            order.append(dom)
    for dom in by_domain:
        if dom not in seen_dom:
            seen_dom.add(dom)
            order.append(dom)
    queues = []
    seen_u = set()
    for dom in order:
        imgs = []
        for r in by_domain.get(dom) or ():
            if not isinstance(r, dict):
                continue
            u = r.get("url")
            if u and (r.get("kind") == "image" or _REPLAY_IMG_RE.search(u)):
                k = _base_image_id(u)
                if k not in seen_u:
                    seen_u.add(k)
                    imgs.append(u)
        if imgs:
            queues.append((dom, imgs, 0))
    out = []
    while len(out) < limit and queues:
        nxt = []
        for dom, imgs, idx in queues:
            if len(out) >= limit:
                break
            take = min(batch, limit - len(out), len(imgs) - idx)
            for u in imgs[idx:idx + take]:
                out.append([dom, u])
            if idx + take < len(imgs):
                nxt.append((dom, imgs, idx + take))
        queues = nxt
    return out


_REP_IDS = itertools.count(1)           # id() of a freed report is reused, so caches key on this


class Hub:
    """Shared, thread-safe stream state. Producer appends; SSE consumers wait on the cond."""

    _RECENT_CAP = 2000

    def __init__(self):
        self.cv = threading.Condition()
        self.run_id = secrets.token_hex(4)  # per-hub token so restart / foreign Last-Event-IDs resend snapshot
        self.seq = 0
        self.total = 0                      # media leaks emitted
        self.pages = 0                      # page leaks emitted
        self.domains: dict[str, int] = {}   # domain -> media count
        self.recent: list[dict] = []        # last N events for late joiners & Last-Event-ID resume
        self.started = time.time()
        self.mode = "?"
        self.source = ""
        self.status = "starting"
        self.done = False
        self.assets = {"gallery": [], "cse": [], "grids": [], "linkcards": []}
        self.report = {"likely": 0, "possible": 0, "total": 0, "pages": 0, "direct_media": 0,
                       "domains": [], "by_domain": {}, "aliases": []}
        self._seen: set[str] = set()
        self._seen_norm: set[str] = set()   # normalized-URL dedup for the live wall (mirror/param dupes)
        self._wall_keep_cache: dict = {}    # (dom, nth) -> [tokens, media_tuple, keep_list, start_idx]
        self._ver = 0
        self._asset_ver = 0
        self._rep_sig = None
        self._rep_id = next(_REP_IDS)
        self.closed = False

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()

    def emit(self, domain: str, url: str, kind: str, count: bool = True):
        self.emit_many(((domain, url, kind),), count=count)

    def emit_many(self, items, count: bool = True) -> int:
        if not items:
            return 0
        emitted = 0
        t_rel = round(time.time() - self.started, 2)
        with self.cv:
            for domain, url, kind in items:
                if url in self._seen:
                    continue
                self._seen.add(url)
                self.seq += 1
                if not count:                   # the published report already counts it
                    pass
                elif kind == "page":
                    self.pages += 1
                else:
                    self.total += 1
                    self.domains[domain] = self.domains.get(domain, 0) + 1
                self.recent.append({"seq": self.seq, "t": t_rel,
                                    "domain": domain, "url": url, "kind": kind})
                emitted += 1
            if emitted:
                if len(self.recent) > self._RECENT_CAP:
                    self.recent = self.recent[-self._RECENT_CAP:]
                self.cv.notify_all()
        return emitted

    def seed_seen(self, urls):
        """Mark URLs as already-seen WITHOUT emitting — used to baseline a file that already
        has stale content at launch, so watch streams only leaks discovered from now on."""
        with self.cv:
            self._seen.update(urls)
            self._seen_norm.update(_base_image_id(u) for u in urls)

    def set_report(self, rep: dict, feed: list):
        """Publish the full report state (real leak data) and refresh the live link feed. Only
        genuinely-new links flash; the rest are seeded so re-polling doesn't re-flash everything."""
        by_dom = rep.get("by_domain") or {}
        for d in rep["domains"]:            # lets an open group notice swapped links at an unchanged count
            d["s"] = zlib.crc32("\n".join(x["url"] for x in (by_dom.get(d["domain"]) or ())[:800]).encode("utf-8", "replace")) & 0xffff
        with self.cv:
            if rep != self.report:
                self._rep_id = next(_REP_IDS)
            self.report = rep
            self.total = rep["total"]
            self.pages = rep["pages"]
            self.domains = {d["domain"]: d["n"] for d in rep["domains"]}
            prev_seq = self.seq
            for it in feed:
                if it["url"] in self._seen:
                    continue
                self._seen.add(it["url"])
                self.seq += 1
                ev = {"seq": self.seq, "domain": it["domain"], "url": it["url"],
                      "kind": it["kind"], "bucket": it.get("bucket", "")}
                self.recent.append(ev)
            if len(self.recent) > self._RECENT_CAP:
                self.recent = self.recent[-self._RECENT_CAP:]
            sig = (rep.get("total"), rep.get("likely"), rep.get("possible"), rep.get("phase"),
                   len(rep.get("domains") or ()), len(rep.get("cse_sites") or ()),
                   len(rep.get("top_leaks") or ()), len(rep.get("mega") or ()))
            changed = self.seq > prev_seq
            if sig != self._rep_sig:
                self._rep_sig = sig
                self._ver += 1
                changed = True
            if changed:
                self.cv.notify_all()

    def set_assets(self, cat: dict):
        with self.cv:
            changed = cat != self.assets
            self.assets = cat
            if changed:
                self._ver += 1
                self._asset_ver += 1
                self.cv.notify_all()

    def set_status(self, s: str):
        with self.cv:
            if s != self.status:
                self.status = s
                self.cv.notify_all()

    def finish(self):
        with self.cv:
            self.done = True
            self.status = "complete"
            self.cv.notify_all()

    def snapshot(self, scan=None, prefix="", slug="", _ver_out=None, _assets_out=None,
                 slim=False, for_batch=False, include_cmd=True):
        with self.cv:
            if _ver_out is not None:
                _ver_out.append(self._ver)
            if _assets_out is not None:
                _assets_out.append(self.assets)
            rep_phase = self.report.get("phase")
            scan_obj = (
                scan.meta_snapshot(include_cmd=include_cmd, include_progress=True)
                if (scan and slim)
                else (scan.snapshot() if scan else _idle_scan_snapshot(slim=slim))
            )
            out = {
                "seq": self.seq, "total": self.total, "pages": self.pages,
                "mode": self.mode, "source": self.source, "status": self.status,
                "done": self.done,
                "asset_counts": {k: len(v) for k, v in self.assets.items()},
                "report": {k: self.report.get(k) for k in
                           ("likely", "possible", "total", "pages", "direct_media",
                            "domains", "aliases", "phase", "cse_sites", "top_leaks",
                            "google_total", "handle", "n_hosting", "n_sites", "quote", "mega")},
                "by_domain": _preview_by_domain(self.report.get("by_domain", {}),
                                                self.report.get("domains", [])),
                "scan": scan_obj,
            }
            if not slim:
                top = sorted(self.domains.items(), key=lambda kv: -kv[1])
                out["domain_count"] = len(self.domains)
                out["elapsed"] = round(time.time() - self.started, 1)
                out["domains"] = [{"domain": d, "n": n} for d, n in top[:60]]
                out["recent"] = self.recent[-40:]
            elif not for_batch and rep_phase == "scanning":
                out["recent"] = self.recent[-40:]
            if not for_batch:
                out["dm"] = DM
                out["chat_enabled"] = _HAVE_CHAT
                out["scan_enabled"] = SCAN_ENABLED
                out["prefix"] = prefix
                out["slug"] = slug
            return out

    def wait_after(self, seq: int, timeout: float):
        """Block until seq advances past `seq` or `timeout`. Return events after seq."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cv:
            while self.seq <= seq and not self.done and not self.closed:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self.cv.wait(rem)
            new = [e for e in self.recent if e["seq"] > seq]
            return new, self.seq, self.done

    def wait_after_state(self, seq: int, ver: int, timeout: float):
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cv:
            while self.seq <= seq and self._ver <= ver and not self.done and not self.closed:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self.cv.wait(rem)
            new = [e for e in self.recent if e["seq"] > seq]
            return new, self.seq, self._ver, self.done


# ── real new scan (reuses pipeline_steps.py — same step FORMAT as public_app) ──
SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{6,24}$")


_STEP_MAP = {
    "scan": 0, "cse": 1, "gshots": 1, "gcapture": 1, "images": 1,
    "seed": 2, "seedurl": 2, "crawl": 3, "clean": 4, "triage": 5,
    "gallery": 6, "export": 7, "report": 7,
}
_STEP_TAG_RE = re.compile(r"\[([a-z]+)\]")
_PROG_PAIR_RE = re.compile(r"\[(\d+)\s*/\s*(\d+)\]")


def _idle_scan_snapshot(slim: bool = False):
    d = {"running": False, "status": "idle", "handle": "", "prefix": "",
         "seq": 0, "rc": None, "cmd": "", "phase": ""}
    if slim:
        d["step_idx"] = -1
        d["prog"] = None
    else:
        d["lines"] = []
    return d


class ScanJob:
    """Runs the REAL pipeline (pipeline_steps.py) in the background and streams its progress lines.
    We reuse the pipeline's `--only` step FORMAT (like the public server) but never reimplement the
    crawler — the evolving deepscan stays authoritative. Runs LIVE in two phases so the browser sees
    Google/CSE images first, then the deep crawl's real leaks streaming in:
        phase 1 — scan,cse,gshots  (presence scan → Google CSE index + thumbnails + synthetic strip)
        phase 2 — seed,crawl,clean,triage,gallery,export  (deep crawl streams media live, then DMCA)
    One ScanJob per session (per shareable slug); the pipeline subprocess itself is serialized across
    sessions by _BIG_SCAN_LOCK (shared slugs_cache.json is not lock-safe)."""

    # Phase 1 runs as TWO concurrent subprocesses so the Google/CSE images print FAST instead of
    # waiting behind the ~375-domain presence scan: the presence scan (+ its leak-index link cards)
    # on one track, the CSE image evidence on the other. build_cse.py reads only --name/--strong
    # (never the scan output) and neither track touches the lock-shared slugs_cache.json, so they
    # are safe to run in parallel within a session. Phase 1 only builds cse.json — gshots does NOT
    # run here: before the crawl exists it can only render CSE tiles (blank when CSE is 429'd), and a
    # phase-1 gshots would also race the mid-scan render (both write {prefix}_images/*.png). Instead
    # the Google-Images grids are rendered MID-SCAN off each crawl wave (_render_gshots_live) and a
    # final authoritative time in phase 2 — both AFTER a crawl exists, so they carry real leak photos.
    SCAN_STEPS = "scan"
    CSE_STEPS = "cse"
    # gshots runs in phase 2 too — AFTER the full crawl + gallery — as the authoritative render. It
    # gets --crawl (and gallery.txt) now, so it enriches the Google-Images grids with real crawled
    # leak photos (and renders them as the SOLE source when CSE 429'd, instead of a blank strip),
    # overwriting the mid-scan grids in {prefix}_images/.
    PHASE2 = "seed,crawl,clean,triage,gallery,gshots,export"

    # Two-wave crawl: the presence scan prints `FOUND <domain>` incrementally (the biggest host is
    # usually found in the first few of 375). Rather than wait for the whole scan, fire a PARTIAL
    # deep crawl on the first wave of found domains CONCURRENTLY with the still-running scan, so real
    # leak media streams into the wall in ~5-10s. The full phase-2 crawl then --resume-merges onto it
    # (carrying those productive domains forward → the live count only ever climbs). Launch the wave
    # once we have WAVE1_MIN domains, or after WAVE1_WAIT s with at least WAVE1_FLOOR — whichever first.
    # Kept small/eager: the biggest hosts (thothd/m.thothd/picazor…) are usually in the first handful
    # of FOUND lines, so a 6-domain wave fires ~20 scan-checks sooner than a 10-domain one with no loss
    # of first-paint content (the full pass crawls the rest anyway).
    WAVE1_MIN = 10
    WAVE1_WAIT = 4.0
    WAVE1_FLOOR = 2

    def __init__(self):
        self.cv = threading.Condition()
        self.running = False
        self.status = "idle"
        self.phase = ""
        self.handle = ""
        self.aliases: list = []     # CLEAN real usernames (handle + user + title-harvested), for report chips
        self.prefix = ""
        self.cmd = ""
        self.events: list = []
        self.seq = 0
        self.run_id = secrets.token_hex(4)   # event ids are only valid within one run
        self.rc = None
        self._step_idx = -1
        self._prog = None
        self._procs = []            # live subprocesses (phase 1 runs two concurrently)
        self._cancelled = False
        self._cancel_ev = threading.Event()
        self._done_ev = threading.Event()
        self._done_ev.set()
        self._gshots_lk = threading.Lock()  # single-flight guard for mid-scan Google-Images renders
        self._gshots_busy = False
        self._gshots_thread = None
        # operator switches from the scan form (both default OFF = everything runs)
        self._no_cse = False            # skip the Google CSE pass (+ the gshots strip it feeds)
        self._no_variations = False     # skip the title-harvest that discovers extra re-upload handles

    def snapshot(self):
        with self.cv:
            return {"running": self.running, "status": self.status, "handle": self.handle,
                    "prefix": self.prefix, "seq": self.seq, "rc": self.rc, "cmd": self.cmd,
                    "phase": self.phase,
                    "lines": [e["line"] for e in self.events[-120:]]}

    def meta_snapshot(self, include_cmd: bool = True, include_progress: bool = False):
        with self.cv:
            d = {"running": self.running, "status": self.status, "handle": self.handle,
                 "prefix": self.prefix, "seq": self.seq, "rc": self.rc, "phase": self.phase}
            if include_cmd:
                d["cmd"] = self.cmd
            if include_progress:
                d["step_idx"] = self._step_idx
                d["prog"] = list(self._prog) if self._prog else None
            return d

    def _log(self, line: str):
        with self.cv:
            self.seq += 1
            self.events.append({"seq": self.seq, "line": line})
            if len(self.events) > 800:
                self.events = self.events[-800:]
            m_step = _STEP_TAG_RE.search(line)
            if m_step:
                si = _STEP_MAP.get(m_step.group(1), -1)
                if si > self._step_idx:
                    self._step_idx = si
            m_prog = _PROG_PAIR_RE.search(line)
            if m_prog:
                self._prog = (int(m_prog.group(1)), int(m_prog.group(2)))
            self.cv.notify_all()

    def _set(self, **kw):
        with self.cv:
            for k, v in kw.items():
                setattr(self, k, v)
            self.cv.notify_all()

    def wait_after(self, seq: int, timeout: float):
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cv:
            while self.seq <= seq and self.running:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self.cv.wait(rem)
            return ([e for e in self.events if e["seq"] > seq], self.seq, self.running)

    def start(self, handle: str, aliases, prefix: str, on_done=None, on_release=None,
              no_cse: bool = False, no_variations: bool = False) -> bool:
        with self.cv:
            if self.running:
                return False
            self._no_cse = bool(no_cse)
            self._no_variations = bool(no_variations)
            self.running = True
            self.status = "starting"
            self.phase = "starting"
            self.handle = handle
            self.prefix = prefix
            _d = os.path.dirname(prefix)                # ensure webscans/ exists before the pipeline writes into it
            if _d:
                os.makedirs(os.path.join(HERE, _d), exist_ok=True)
            self.events = []
            self.seq = 0
            self.run_id = secrets.token_hex(4)
            self.rc = None
            self._step_idx = -1
            self._prog = None
            self.cmd = ""
            self._cancelled = False
            self._cancel_ev.clear()
            self._done_ev.clear()
        threading.Thread(target=self._run, args=(handle, aliases, prefix, on_done, on_release),
                         daemon=True).start()
        return True

    def wait_stopped(self, timeout: float = 4.0) -> bool:
        return self._done_ev.wait(timeout)

    @staticmethod
    def _kill_proc_group(proc, sig):
        import signal
        try:
            # start_new_session=True guarantees pgid == proc.pid even if the leader already exited
            if proc.returncode is not None:
                try:
                    os.kill(proc.pid, 0)
                    return      # reaped, yet the pid is alive: it was reused by a stranger, our group is gone
                except ProcessLookupError:
                    pass        # no such process, but its children may still hold the group
            os.killpg(proc.pid, sig)
            return
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except Exception:
            pass

    def cancel(self):
        import signal
        self._cancel_ev.set()
        self._set(_cancelled=True)
        with _BIG_SCAN_CV:
            _BIG_SCAN_CV.notify_all()
        with self.cv:
            procs = list(self._procs)
        if not procs:
            self._log("■ scan cancelled")
            return
        # the pipeline spawns children (leak_scanner/crawler); kill each whole process group.
        # Phase 1 runs two subprocesses at once, so cancel must reap them all.
        for p in procs:
            self._kill_proc_group(p, signal.SIGTERM)
        for _ in range(20):                 # give them ~2s to die, then SIGKILL the groups
            if all(p.poll() is not None for p in procs):
                break
            time.sleep(0.1)
        for p in procs:
            self._kill_proc_group(p, signal.SIGKILL)
        self._log("■ scan cancelled")

    def _run_pipeline(self, argv, line_cb=None) -> int:
        import signal
        import subprocess
        with self.cv:
            if self._cancelled:
                return 1
        proc = subprocess.Popen(argv, cwd=HERE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1,
                                start_new_session=True)   # own group → cancel kills children
        with self.cv:
            if self._cancelled:
                cancel_now = True
            else:
                self._procs.append(proc)
                cancel_now = False
        if cancel_now:
            self._kill_proc_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=0.5)
            except Exception:
                self._kill_proc_group(proc, signal.SIGKILL)
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            return 1
        try:
            for ln in proc.stdout:
                s = ln.rstrip()
                self._log(s)
                if line_cb:                      # e.g. sniff `FOUND <domain>` to start a partial crawl
                    try:
                        line_cb(s)
                    except Exception:
                        pass
            return proc.wait()
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            if self._cancelled:
                self._kill_proc_group(proc, signal.SIGKILL)
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            with self.cv:
                if proc in self._procs:
                    self._procs.remove(proc)

    def _render_gshots_live(self, common):
        """Render the Google-Images grids from the GROWING crawl checkpoint MID-SCAN, so the strip
        fills while the deep crawl is still running — not only at the phase-2 finish. Single-flight
        (a render already in flight skips the trigger) and non-blocking (own daemon thread), so it
        never stalls the crawl pump. Safe alongside crawl waves: build_google_shots only READS the
        atomically-written {prefix}.crawl.json + cse.json and writes {prefix}_images/, the same files
        the live report already reads mid-scan. Each render overwrites the last, so the strip keeps
        refreshing as more leaks are crawled; phase-2's final gshots is the authoritative pass."""
        if self._cancelled or self._no_cse:      # no cse.json → the strip has no source; don't spawn
            return
        with self._gshots_lk:
            if self._gshots_busy or self._cancelled:
                return
            self._gshots_busy = True

        def _work():
            try:
                self._run_pipeline(common + ["--only", "gshots"])
            except Exception as e:
                self._log(f"  (mid-scan gshots render skipped: {e})")
            finally:
                with self._gshots_lk:
                    self._gshots_busy = False
        th = threading.Thread(target=_work, daemon=True)
        with self._gshots_lk:
            self._gshots_thread = th
        th.start()

    def _run(self, handle, aliases, prefix, on_done, on_release):
        global _BIG_SCAN_BUSY
        import shlex
        import shutil as _sh
        import tempfile
        tmp = ""
        try:
            slugsan = re.sub(r"[^a-z0-9]", "", handle.lower()) or "client"
            names = list(dict.fromkeys([handle] + [a for a in (aliases or []) if a.strip()]))
            if self._no_variations:
                self._log("  ↳ name variations OFF — scanning only the handle + aliases you typed "
                          "(no title-harvest of extra re-upload handles)")
            elif not self._cancelled:
                try:
                    from title_aliases import harvest_aliases
                    extra = [a for a in (aliases or []) if a.strip()]
                    discovered = harvest_aliases(handle=handle, name=handle, seeds=extra,
                                                 rounds=2, max_urls=48, timeout=12)
                    fresh = [a for a in discovered if a.lower() not in {n.lower() for n in names}]
                    if fresh:
                        names += fresh
                        self._log(f"  ↳ title-harvest: +{len(fresh)} real alias(es) from aggregator titles — "
                                  + ", ".join(fresh[:12]) + (" …" if len(fresh) > 12 else ""))
                except Exception as e:
                    self._log(f"  ↳ title-harvest skipped ({type(e).__name__}: {e})")
            if self._cancelled:
                with self.cv:
                    self.rc = 1
                    self.status = "cancelled"
                self._log("■ scan finished rc=1")
                return
            _wipe_webscan_scratch(prefix)           # start FRESH — never reuse a prior scan's crawl/cache
            self.aliases = list(names)
            _write_real_aliases(prefix, names)
            # beside the pipeline, not in it: a queued scan shows its Mega folders while it waits
            threading.Thread(target=_find_mega, args=(prefix, names, self._log, lambda: not self._cancelled),
                             daemon=True).start()
            tmp = tempfile.mkdtemp(prefix="livescan-")
            nf = os.path.join(tmp, "names.txt")
            with open(nf, "w", encoding="utf-8") as fh:
                fh.write("\n".join(names) + "\n")
            common = [sys.executable, PIPELINE, "--name", handle, "--brand", handle, "--slug", slugsan,
                      "--prefix", prefix, "--aliases-file", nf, "--strong", ",".join(names[:3]),
                      "--google-shots", "cse", "--no-live-chat"]
            p1_scan = common + ["--only", self.SCAN_STEPS]
            p1_cse = common + ["--only", self.CSE_STEPS]
            p2_steps = (",".join(s for s in self.PHASE2.split(",") if s != "gshots")
                        if self._no_cse else self.PHASE2)
            phase2 = common + ["--only", p2_steps, "--resume-crawl"]
            cmds = [p1_scan] + ([] if self._no_cse else [p1_cse]) + [phase2]
            self._set(cmd="\n".join(shlex.join(c) for c in cmds))
            off = [n for n, on in (("CSE", self._no_cse), ("variations", self._no_variations)) if on]
            self._log(f"▶ live deep scan for @{handle}  ({len(names)} alias(es)) — prefix {prefix}"
                      + (f"  ·  off: {', '.join(off)}" if off else ""))
            self._log("  full command (copy to reproduce this exact run):")
            for c in cmds:
                self._log("    " + shlex.join(c))
            # serialize the ACTUAL pipeline subprocess across sessions — shared slugs_cache.json is
            # not lock-safe. A queued scan wakes immediately if cancelled instead of blocking its slot.
            got_big = False
            with _BIG_SCAN_CV:
                _BIG_SCAN_QUEUE.append(self)        # first come, first served
                try:
                    if (_BIG_SCAN_BUSY or _BIG_SCAN_QUEUE[0] is not self) and not self._cancelled:
                        self._set(phase="queued", status="queued — another scan is running; you'll pick up shortly…")
                        self._log("… queued — another deep scan is crawling; waiting for it to finish …")
                        while (_BIG_SCAN_BUSY or _BIG_SCAN_QUEUE[0] is not self) and not self._cancelled:
                            _BIG_SCAN_CV.wait()
                    if not self._cancelled:
                        _BIG_SCAN_BUSY = True
                        got_big = True
                finally:
                    _BIG_SCAN_QUEUE.remove(self)
                    _BIG_SCAN_CV.notify_all()
            rc1 = rc2 = None
            late_google = False
            found, found_set = [], set()
            found_lock = threading.Lock()
            crawled_set = set()
            scan_running = {"on": True}
            pump = {"thread": None, "waves": 0, "t0": time.monotonic()}
            FOUND_RE = re.compile(r"\bFOUND\s+([a-z0-9][a-z0-9.\-]*\.[a-z]{2,})", re.I)

            def _on_scan_line(s):
                m = FOUND_RE.search(s)
                if m:
                    d = m.group(1).lower()
                    with found_lock:
                        if d not in found_set:
                            found_set.add(d)
                            found.append(d)

            def _crawl_pump():
                first = True
                while not self._cancelled:
                    with found_lock:
                        batch = [d for d in found if d not in crawled_set]
                    if first:
                        ready = len(batch) >= self.WAVE1_MIN or (
                            (time.monotonic() - pump["t0"]) >= self.WAVE1_WAIT and len(batch) >= self.WAVE1_FLOOR)
                        if not ready:
                            if not scan_running["on"]:
                                if not batch:
                                    break
                            else:
                                self._cancel_ev.wait(0.5)
                                continue
                    elif not batch:
                        if not scan_running["on"]:
                            break
                        self._cancel_ev.wait(0.5)
                        continue
                    with found_lock:
                        batch = [d for d in found if d not in crawled_set]
                        crawled_set.update(batch)
                    if not batch:
                        continue
                    argvp = (common + ["--only", "crawl", "--domains", ",".join(batch), "--partial-crawl"]
                             + ([] if first else ["--resume-crawl"]))
                    self._log(f"── live crawl wave {pump['waves'] + 1} · {len(batch)} new domain(s) "
                              f"({len(crawled_set)} crawled so far) → leaks stream while the scan runs ──")
                    self._run_pipeline(argvp)
                    pump["waves"] += 1
                    first = False
                    self._render_gshots_live(common)

            try:
                if got_big and not self._cancelled:
                    cse_rc = {}
                    t_cse = None
                    if self._no_cse:
                        self._set(phase="scan", status="phase 1/2 · presence scan (CSE off)")
                        self._log("── PHASE 1/2 · presence scan ‖ rolling crawl — Google/CSE evidence OFF ──")
                    else:
                        self._set(phase="cse", status="phase 1/2 · Google & CSE evidence (concurrent)")
                        self._log("── PHASE 1/2 · Google + CSE evidence ‖ presence scan ‖ rolling crawl (concurrent) ──")
                        t_cse = threading.Thread(target=lambda: cse_rc.__setitem__("rc", self._run_pipeline(p1_cse)),
                                                 daemon=True)
                        t_cse.start()
                    pump["thread"] = threading.Thread(target=_crawl_pump, daemon=True)
                    pump["thread"].start()
                    rc_scan = self._run_pipeline(p1_scan, line_cb=_on_scan_line)
                    scan_running["on"] = False
                    if t_cse and not google_browser.configured():
                        t_cse.join()
                    rc1 = rc_scan if rc_scan else cse_rc.get("rc", 0)
                    if pump["thread"]:
                        self._log("  … finishing the last live crawl wave before the full deep pass (no data lost) …")
                        pump["thread"].join()
                    if t_cse and t_cse.is_alive():
                        late_google = True
                        self._log("  … Google is still answering: the deep crawl starts without waiting for it …")
                if got_big and not self._cancelled:
                    self._set(phase="crawl", status="phase 2/2 · deep crawl (live)")
                    self._log("── PHASE 2/2 · deep crawl — full depth over every domain, real media streams in live, deduped ──")
                    for _ in range(120):
                        with self._gshots_lk:
                            if not self._gshots_busy or self._cancelled:
                                break
                        self._cancel_ev.wait(0.5)
                    if not self._cancelled:
                        rc2 = self._run_pipeline(phase2)
                    if late_google:
                        t_cse.join()
                        if not self._cancelled:
                            self._run_pipeline(common + ["--only", "gshots"])
            finally:
                if got_big:
                    with _BIG_SCAN_CV:
                        _BIG_SCAN_BUSY = False
                        _BIG_SCAN_CV.notify_all()
            rc = 1 if self._cancelled else (rc2 if rc2 is not None else (rc1 if rc1 is not None else 1))
            with self.cv:
                self.rc = rc
                self.status = "complete ✓" if rc == 0 else ("cancelled" if self._cancelled
                                                             else f"finished (rc={rc})")
            self._log(f"■ scan finished rc={rc}")
            if rc == 0 and on_done:
                try:
                    on_done(prefix)
                    self._log(f"→ report ready for @{self.handle} ({prefix})")
                except Exception as e:
                    self._log(f"  (report finalize failed: {e})")
        except Exception as e:
            with self.cv:
                self.rc = 1
                self.status = f"error: {e}"
            self._log(f"✗ scan error: {e}")
        finally:
            with self._gshots_lk:
                gt = self._gshots_thread
            if gt is not None and gt.is_alive():
                gt.join(timeout=3.0)
            if tmp:
                _sh.rmtree(tmp, ignore_errors=True)
            _cleanup_scan_tmps(prefix)
            with self.cv:
                self.running = False
                self.phase = "done"
                self.cv.notify_all()
            self._done_ev.set()
            if on_release:
                try:
                    on_release()
                except Exception:
                    pass


# ── multi-tenant sessions (one live report + scan per shareable /s/<slug>) ─────
# Every visitor who starts a scan gets an unguessable slug; the report, the growing crawl, the
# streamed images and the scan console are all keyed by it — so many people run and watch their OWN
# scans at once and share a /s/<slug> link. Mirrors public_app.py (JOBS registry + token_urlsafe
# slug + a unique, injective webscan_ scratch prefix per scan so cleanups never cross-delete).
MAX_LIVE_SCANS = int(os.environ.get("MAX_LIVE_SCANS", "4"))     # concurrent scans admitted
SESSION_TTL = float(os.environ.get("SESSION_TTL", "21600"))    # 6h idle → GC (relaunchable from disk)
MAX_INMEM_SESSIONS = int(os.environ.get("MAX_INMEM_SESSIONS", "24"))  # LRU cap on idle in-memory sessions
_SCAN_SLOTS = threading.BoundedSemaphore(MAX_LIVE_SCANS)
_MEGA_SLOTS = threading.BoundedSemaphore(4)
_MEGA_INFLIGHT: set = set()
_MEGA_INFLIGHT_LOCK = threading.Lock()
_SIDECAR_CACHE: "collections.OrderedDict" = collections.OrderedDict()  # fname -> (stat sig, parsed_item)
_SESS_DIR_SIG_CACHE = [None, (), {}, 0.0]                              # [dir_sig, disk_tuple, disk_items_by_slug, checked at]
_SESS_RECHECK_S = 1.0
_SESS_CACHE_LOCK = threading.Lock()
_SESS_DISK_GEN = 0
_EVICTED: "collections.OrderedDict" = collections.OrderedDict()        # slug -> (evicted at, total, finished ScanJob or None)
_ALLOC_TRIM_FN = None
_ALLOC_TRIM_AT = 0.0
_ALLOC_TRIM_LOCK = threading.Lock()
_BIG_SCAN_CV = threading.Condition()
_BIG_SCAN_BUSY = False
_BIG_SCAN_QUEUE: list = []
SESS_DIR = os.path.join(HERE, ".live_sessions")                # tiny per-slug sidecars survive restart


def _tune_glibc_allocator():
    """Cap Linux glibc per-thread malloc arenas so transient HTTP/scan threads reuse arenas instead of
    pinning fragmented 64 MB arenas in RSS after idle sessions are evicted."""
    global _ALLOC_TRIM_FN
    if sys.platform != "linux":
        return
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        libc.mallopt(-8, 2)  # M_ARENA_MAX = -8
        _ALLOC_TRIM_FN = libc.malloc_trim
    except Exception:
        pass


def _maybe_trim_allocator():
    global _ALLOC_TRIM_AT
    fn = _ALLOC_TRIM_FN
    if fn is None:
        return
    now = time.monotonic()
    with _ALLOC_TRIM_LOCK:
        if now - _ALLOC_TRIM_AT < 2.0:
            return
        _ALLOC_TRIM_AT = now
    try:
        fn(0)
    except Exception:
        pass


# All webscan_ scratch artifacts live UNDER this subdir (kept out of the repo root). The prefix carries
# the folder ("webscans/webscan_<sha>") so every pipeline path (<prefix>.crawl.json, <prefix>_images/…)
# lands inside it automatically; os.path.basename(prefix) stays "webscan_<sha>" so the campaigns/exports
# and startswith("webscan_") guards are unaffected.
WEBSCAN_DIR = os.environ.get("WEBSCAN_DIR", "webscans")


def _prefix_for_slug(slug: str) -> str:
    """Injective scratch prefix — matches ^webscan_[a-z0-9]+$ so two concurrent scans never collide
    on disk (and one's cleanup can't delete another's files, incl. on case-insensitive volumes).
    Namespaced under WEBSCAN_DIR/ so scans don't litter the repo root."""
    os.makedirs(os.path.join(HERE, WEBSCAN_DIR), exist_ok=True)
    return os.path.join(WEBSCAN_DIR, "webscan_" + hashlib.sha1(slug.encode("utf-8")).hexdigest()[:16])


class LiveSession:
    """One shareable live report: its own Hub (stream state), ScanJob (subprocess), scratch prefix
    and producer thread, keyed by an unguessable slug → /s/<slug>."""

    def __init__(self, slug, handle="", aliases=None, prefix="", readonly=False):
        self.slug = slug
        self.handle = handle
        self.aliases = aliases or []
        self.prefix = prefix or (_prefix_for_slug(slug) if slug else "")
        self.assets_dir = _assets_dir_for(self.prefix) if self.prefix else HERE
        self.hub = Hub()
        self.scan = ScanJob()
        self.readonly = readonly            # lazily rebuilt from disk (a done link) — no live scan
        self.auto = True                    # False on LANDING under legacy --mode replay/watch/auto
        self.created = time.time()
        self.last_used = self.created
        self.viewers = 0
        self._producer = None
        self._prod_lock = threading.Lock()
        self._hydrate_lock = threading.Lock()
        self._hydrated = False
        self._deleted = False
        self._evicted = False
        self._wake = threading.Event()

    def snapshot(self, _ver_out=None, _assets_out=None, slim=False, for_batch=False, include_cmd=True):
        return self.hub.snapshot(scan=self.scan, prefix=self.prefix, slug=self.slug,
                                 _ver_out=_ver_out, _assets_out=_assets_out,
                                 slim=slim, for_batch=for_batch, include_cmd=include_cmd)

    def ensure_producer(self):
        if not self.auto:                   # a legacy replay/watch producer owns this hub instead
            return
        with self._prod_lock:
            if self._producer and self._producer.is_alive():
                return
            self._producer = threading.Thread(target=producer_session, args=(self,), daemon=True)
            self._producer.start()


SESSIONS: dict = {}
SESSIONS_LOCK = threading.Lock()
_DELETING: list = []         # slugs being deleted: a viewer coming back must not rebuild them from disk


def _persist_session(sess):
    global _SESS_DISK_GEN
    tmp = ""
    try:
        os.makedirs(SESS_DIR, exist_ok=True)
        path = os.path.join(SESS_DIR, sess.slug + ".json")
        tmp = f"{path}.tmp.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"slug": sess.slug, "handle": sess.handle, "aliases": sess.aliases,
                       "prefix": sess.prefix, "created": sess.created}, fh)
        os.replace(tmp, path)
        with _SESS_CACHE_LOCK:
            _SESS_DISK_GEN += 1
    except Exception:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _load_session_sidecar(slug):
    try:
        with open(os.path.join(SESS_DIR, slug + ".json"), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _slug_known(slug: str) -> bool:
    """True if this slug is a real report — a live in-memory session OR a persisted sidecar."""
    if not slug or not SLUG_RE.match(slug):
        return False
    with SESSIONS_LOCK:
        if slug in SESSIONS:
            return True
    return _load_session_sidecar(slug) is not None


def _recover_slug(path: str):
    """Best-effort recovery of a MISREAD /s/<slug> link. The thin second slash gets read as
    l / 1 / I / | or dropped entirely, so '.../s/zAbc…' arrives as '.../slzAbc…' or '.../szAbc…'.
    Returns a KNOWN slug to redirect to, or None — it only ever returns a slug that already
    exists, so a stray /s… path can never be mis-routed onto a stranger's report."""
    if not path.startswith("/s"):
        return None
    tail = path[2:].lstrip("/")                       # text after '/s', minus the slash if it survived
    cands = [tail]
    if tail and tail[0] in "lI1|/":                   # a slash misread as one of these, glued to the slug
        cands.append(tail[1:])
    for c in cands:
        if _slug_known(c):
            return c
    return None


def _disk_sessions():
    """Cached (disk_sig_tuple, {slug: item_dict}) for SESS_DIR. The folder's mtime misses a file rewritten in
    place, so the files are re-stat'ed once a second; unchanged ones are never opened again."""
    now = time.monotonic()
    try:
        st_dir = os.stat(SESS_DIR)
        dir_sig = (SESS_DIR, _SESS_DISK_GEN, st_dir.st_mtime_ns, st_dir.st_ctime_ns, st_dir.st_size)
    except OSError:
        dir_sig = (SESS_DIR, _SESS_DISK_GEN, None, None, None)
    with _SESS_CACHE_LOCK:
        if _SESS_DIR_SIG_CACHE[0] == dir_sig and now - _SESS_DIR_SIG_CACHE[3] < _SESS_RECHECK_S:
            return _SESS_DIR_SIG_CACHE[1], _SESS_DIR_SIG_CACHE[2]
    disk = []
    items = {}
    seen_files = set()
    try:
        with os.scandir(SESS_DIR) as it:
            entries = [e for e in it if e.name.endswith(".json")]
    except FileNotFoundError:
        entries = []
    except OSError:                  # too many open files: keep the last good answer, never cache an empty one
        with _SESS_CACHE_LOCK:
            return _SESS_DIR_SIG_CACHE[1], _SESS_DIR_SIG_CACHE[2]
    for e in entries:
        seen_files.add(e.name)
        try:
            st = e.stat()
            sig = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)
        except OSError:
            continue
        with _SESS_CACHE_LOCK:
            cached = _SIDECAR_CACHE.get(e.name)
            if cached is not None:
                _SIDECAR_CACHE.move_to_end(e.name)
        if cached is not None and cached[0] == sig:
            item = cached[1]
        else:
            try:
                with open(e.path, encoding="utf-8") as fh:
                    d = json.load(fh)
            except Exception:
                continue
            slug = d.get("slug") or os.path.splitext(e.name)[0]
            item = {"slug": slug, "handle": clean_handle(d.get("handle")) or "?",
                    "prefix": os.path.basename(d.get("prefix") or ""),
                    "created": d.get("created") or 0.0,
                    "state": "done", "status": "", "total": None, "viewers": 0}
            with _SESS_CACHE_LOCK:
                _SIDECAR_CACHE[e.name] = (sig, item)
                _SIDECAR_CACHE.move_to_end(e.name)
                while len(_SIDECAR_CACHE) > 2048:
                    _SIDECAR_CACHE.popitem(last=False)
        items[item["slug"]] = item
        disk.append((e.name,) + sig)
    disk.sort()
    disk_t = tuple(disk)
    with _SESS_CACHE_LOCK:
        for k in list(_SIDECAR_CACHE):
            if k not in seen_files:
                del _SIDECAR_CACHE[k]
        _SESS_DIR_SIG_CACHE[:] = [dir_sig, disk_t, items, now]
    return disk_t, items


def _sessions_sig():
    """Cheap change signature for /api/sessions (unchanged across idle eviction/reload -> cache hits)."""
    disk_t, disk_items = _disk_sessions()
    overlay = {}
    with SESSIONS_LOCK:
        deleting = tuple(sorted(_DELETING))
        del_set = set(deleting)
        for slug, sess in SESSIONS.items():
            if slug in del_set:
                continue
            sc = sess.scan
            running = bool(sc and sc.running)
            phase = (getattr(sc, "phase", "") or "")
            state = "queued" if (running and phase == "queued") else ("running" if running else "done")
            overlay[slug] = (
                clean_handle(sess.handle) or "?",
                os.path.basename(sess.prefix or ""),
                getattr(sess, "created", 0.0),
                state,
                (getattr(sc, "status", "") or "")[:140],
                getattr(sess.hub, "total", None),
                getattr(sess, "viewers", 0),
            )
        for slug, (_, total, scan) in _EVICTED.items():
            if slug in overlay or slug in del_set:
                continue
            base = disk_items.get(slug)
            if base is not None:
                overlay[slug] = (
                    base["handle"], base["prefix"], base["created"],
                    "done", (scan.status if scan else "idle")[:140], total, 0,
                )
    return (disk_t, deleting, tuple(sorted(overlay.items())))


def _sessions_list() -> list:
    """Every scan this server knows about — the live (in-memory) ones AND the on-disk sidecars that
    survive a restart — tagged running / queued / done, for the public 'Live scans on this server'
    panel. In-memory state wins (authoritative for the live scans); disk-only slugs are history."""
    _, disk_items = _disk_sessions()
    items = {slug: dict(it) for slug, it in disk_items.items()}
    with SESSIONS_LOCK:
        for slug in _DELETING:
            items.pop(slug, None)
        for slug, sess in list(SESSIONS.items()):
            sc = sess.scan
            running = bool(sc and sc.running)
            phase = (getattr(sc, "phase", "") or "")
            state = "queued" if (running and phase == "queued") else ("running" if running else "done")
            items[slug] = {"slug": slug, "handle": clean_handle(sess.handle) or "?",
                           "prefix": os.path.basename(sess.prefix or ""),
                           "created": getattr(sess, "created", 0.0),
                           "state": state,
                           "status": (getattr(sc, "status", "") or "")[:140],
                           "total": getattr(sess.hub, "total", None),
                           "viewers": getattr(sess, "viewers", 0)}
        for slug, (_, total, scan) in _EVICTED.items():
            if slug in items and slug not in SESSIONS:
                items[slug].update(total=total, status=(scan.status if scan else "idle")[:140])
    rank = {"running": 0, "queued": 1, "done": 2}
    out = sorted(items.values(), key=lambda x: (rank.get(x["state"], 3), -(x["created"] or 0)))
    return out


def _delete_session(slug: str):
    with SESSIONS_LOCK:
        _DELETING.append(slug)
    try:
        return _delete_session_now(slug)
    finally:
        with SESSIONS_LOCK:
            _DELETING.remove(slug)


def _delete_session_now(slug: str):
    """Forget a scan: cancel it if running, drop it from memory, delete its sidecar, and wipe the
    webscan_ scratch (crawl/cse/export/images). GUARDED to the webscan_ namespace so it can never
    touch a real campaign. Returns (ok, error)."""
    if not slug or not SLUG_RE.match(slug):
        return False, "bad slug"
    prefix = ""
    with SESSIONS_LOCK:
        sess = SESSIONS.get(slug)
    if sess is not None:
        prefix = sess.prefix or ""
        sess._deleted = True
        sess._wake.set()
        sess.hub.close()
        with SESSIONS_LOCK:
            SESSIONS.pop(slug, None)
            _EVICTED.pop(slug, None)
        try:
            if sess.scan and sess.scan.running:
                sess.scan.cancel()
                sess.scan.wait_stopped(timeout=4.0)
        except Exception:
            pass
    if not prefix:
        with SESSIONS_LOCK:
            _EVICTED.pop(slug, None)
        prefix = (_load_session_sidecar(slug) or {}).get("prefix") or ""
    global _SESS_DISK_GEN
    try:
        os.remove(os.path.join(SESS_DIR, slug + ".json"))
        with _SESS_CACHE_LOCK:
            _SESS_DISK_GEN += 1
    except FileNotFoundError:
        pass
    except Exception as e:
        return False, str(e)
    if prefix and os.path.basename(prefix).startswith("webscan_"):
        google_browser.forget(os.path.join(HERE, WEBSCAN_DIR), _aliases_for(prefix))
        _wipe_webscan_scratch(prefix)
    return True, ""


def _has_artifacts(prefix) -> bool:
    return bool(_newest_crawl(prefix)
                or os.path.exists(os.path.join(HERE, f"{prefix}.cse.json"))
                or os.path.exists(os.path.join(HERE, "exports", f"{prefix}_latest", "metadata.jsonl")))


def session_gc():
    """Evict finished, unwatched sessions past SESSION_TTL or above MAX_INMEM_SESSIONS (LRU).
    Running/queued scans and watched sessions (viewers > 0) are never evicted; evicted sessions
    keep all on-disk artifacts and rebuild identically on demand. Caller holds SESSIONS_LOCK."""
    now = time.time()
    idle = []
    drop = []
    for s, sess in SESSIONS.items():
        if sess.scan.running or sess.viewers > 0:
            continue
        last_t = getattr(sess, "last_used", sess.created)
        if now - last_t > SESSION_TTL:
            drop.append(s)
        elif sess.readonly or sess.hub.total:     # nothing found = nothing on disk: evicting it would kill the link
            idle.append((last_t, s))
    if MAX_INMEM_SESSIONS >= 0 and len(idle) > MAX_INMEM_SESSIONS:
        idle.sort()
        drop.extend(s for _, s in idle[:len(idle) - MAX_INMEM_SESSIONS])
    for s in drop:
        ev = SESSIONS.pop(s, None)
        if ev is not None:
            ev._evicted = True
            ev._wake.set()
            sc = ev.scan if ev.scan.events else None
            if sc is not None:
                with sc.cv:
                    sc.events = sc.events[-120:]
            _EVICTED[s] = (now, ev.hub.total, sc)
            _EVICTED.move_to_end(s)
    while _EVICTED and (len(_EVICTED) > 256 or now - next(iter(_EVICTED.values()))[0] > SESSION_TTL):
        _EVICTED.popitem(last=False)
    return len(drop)


def _fast_report_sig(prefix: str, crawl_path):
    if not prefix:
        return None
    meta = os.path.join(HERE, "exports", f"{prefix}_latest", "metadata.jsonl")
    return (_file_sig(_mega_path(prefix)), _file_sig(crawl_path) if crawl_path else None, _file_sig(meta))


def _refresh_session(sess):
    """Refresh an unwatched session's Hub inline only when its disk stat signature changed (0 threads)."""
    hub, prefix, scan = sess.hub, sess.prefix, sess.scan
    if sess._hydrated and not scan.running and prefix:
        now = time.monotonic()
        if (now - getattr(sess, "_last_cat_check", 0.0) < 2.0
                and _fast_report_sig(prefix, getattr(sess, "_known_crawl", None)) == getattr(sess, "_fast_sig", None)):
            return
    with sess._hydrate_lock:
        if sess._deleted:
            return
        disk_sig = _session_disk_sig(sess.assets_dir, prefix, scan)
        if disk_sig != getattr(sess, "_hydrated_sig", None):
            try:
                rep = build_report_live(sess.assets_dir, prefix, scan)
                hub.mode = "report"
                hub.source = f"live crawl · {prefix}" if prefix else "(no scan yet)"
                hub.set_report(rep, _feed_sample(rep))
                sess._hydrated_sig = disk_sig
                if scan.running:
                    hub.set_status(f"scanning @{scan.handle} — {scan.status} · "
                                   f"{rep['total']:,} links / {len(rep['domains'])} sites so far")
                elif rep["total"]:
                    hub.set_status(f"{rep['likely']:,} likely · {rep['possible']:,} possible · "
                                   f"{len(rep['domains'])} sites · {rep['direct_media']:,} direct media")
                else:
                    hub.set_status("no scan yet — start a deep scan to begin")
            except Exception:
                pass
        if prefix:
            try:
                cat_sig = _catalog_roots_sig(sess.assets_dir, prefix)
                if cat_sig != getattr(sess, "_hydrated_cat_sig", None):
                    hub.set_assets(build_catalog(sess.assets_dir, prefix))
                    sess._hydrated_cat_sig = cat_sig
            except Exception:
                pass
            cp = disk_sig[4] if len(disk_sig) > 4 else None
            sess._known_crawl = cp
            sess._fast_sig = _fast_report_sig(prefix, cp)
            sess._last_cat_check = time.monotonic()
        sess._hydrated = True


def _start_mega_once(prefix: str, aliases, wanted):
    """Run _find_mega at most once in-flight per prefix, bounded by _MEGA_SLOTS."""
    with _MEGA_INFLIGHT_LOCK:
        if prefix in _MEGA_INFLIGHT:
            return
        _MEGA_INFLIGHT.add(prefix)

    def _work():
        try:
            with _MEGA_SLOTS:
                if wanted() and not os.path.exists(_mega_path(prefix)):
                    _find_mega(prefix, aliases, wanted=wanted)
        finally:
            with _MEGA_INFLIGHT_LOCK:
                _MEGA_INFLIGHT.discard(prefix)

    threading.Thread(target=_work, daemon=True).start()


def _catalog_roots_sig(assets_dir: str, prefix: str):
    if not prefix:
        return None
    base = os.path.basename(prefix)
    roots = []
    for r in (assets_dir, HERE, os.path.join(HERE, "campaigns", base)):
        if r and os.path.isdir(r) and r not in roots:
            roots.append(r)
    return (tuple(roots), _catalog_sig(roots, prefix)) if roots else ("empty", _file_sig(_p_cse(prefix)) if _p_cse(prefix) else None)


def _session_disk_sig(assets_dir: str, prefix: str, scan):
    running = bool(scan and scan.running and scan.prefix == prefix)
    sc_tup = (
        bool(scan and scan.running),
        getattr(scan, "phase", "") if scan else "",
        getattr(scan, "status", "") if scan else "",
        getattr(scan, "handle", "") if scan else "",
        tuple(getattr(scan, "aliases", ()) or ()) if scan else (),
    )
    if not prefix:
        return (prefix, sc_tup)
    adir = _assets_dir_for(prefix)
    cp = _newest_crawl(prefix)
    exdir = os.path.join(HERE, "exports", f"{prefix}_latest")
    meta = os.path.join(exdir, "metadata.jsonl")
    cse_p = _p_cse(prefix)
    base = os.path.basename(prefix)
    return (
        prefix, adir, running, sc_tup,
        cp, _file_sig(cp) if cp else None,
        _file_sig(meta), _file_sig(exdir),
        cse_p, _file_sig(cse_p) if cse_p else None,
        _file_sig(_mega_path(prefix)),
        _file_sig(_real_aliases_path(prefix)),
        _file_sig(os.path.join(HERE, "campaigns", base, f"{base}.real_aliases.txt")),
        _file_sig(os.path.join(adir, f"{prefix}-aliases.txt")),
        _file_sig(os.path.join(exdir, f"{prefix}-aliases.txt")),
    )


def _hydrate_session(sess):
    """Populate a disk-rebuilt readonly session once before the first /api/state or SSE snapshot."""
    with sess._hydrate_lock:
        if sess._hydrated:
            return
        hub, prefix = sess.hub, sess.prefix
        hub.mode = "report"
        hub.source = f"live crawl · {prefix}" if prefix else "(no scan yet)"
        if prefix:
            try:
                cat_sig = _catalog_roots_sig(sess.assets_dir, prefix)
                hub.set_assets(build_catalog(sess.assets_dir, prefix))
                sess._hydrated_cat_sig = cat_sig
            except Exception:
                pass
        try:
            disk_sig = _session_disk_sig(sess.assets_dir, prefix, sess.scan)
            rep = build_report_live(sess.assets_dir, prefix, sess.scan)
            hub.set_report(rep, _feed_sample(rep))
            sess._hydrated_sig = disk_sig
            if prefix:
                cp = disk_sig[4] if len(disk_sig) > 4 else None
                sess._known_crawl = cp
                sess._fast_sig = _fast_report_sig(prefix, cp)
                sess._last_cat_check = time.monotonic()
            if rep["total"]:
                hub.set_status(f"{rep['likely']:,} likely · {rep['possible']:,} possible · "
                               f"{len(rep['domains'])} sites · {rep['direct_media']:,} direct media")
            else:
                hub.set_status("no scan yet — start a deep scan to begin")
        except Exception:
            pass
        sess._hydrated = True


def session_get(slug, create_readonly=True):
    """In-memory session for a slug, or lazily rebuild a read-only (done) one from the on-disk
    artifacts + sidecar so a /s/<slug> link keeps working after a restart / GC. None if unknown."""
    if not slug or not SLUG_RE.match(slug):
        return None
    with SESSIONS_LOCK:
        sess = SESSIONS.get(slug)
        if sess is not None:
            sess.last_used = time.time()
    if sess:
        if sess.readonly and not sess._hydrated:
            _hydrate_session(sess)
            with SESSIONS_LOCK:
                if SESSIONS.get(slug) is not sess:
                    return None
        return sess
    if not create_readonly:
        return None
    side = _load_session_sidecar(slug)
    prefix = (side or {}).get("prefix") or _prefix_for_slug(slug)
    if not _has_artifacts(prefix):
        return None                                     # unknown link — nothing on disk for it
    cand = LiveSession(slug, handle=(side or {}).get("handle", ""),
                       aliases=(side or {}).get("aliases", []), prefix=prefix, readonly=True)
    # Seed the rebuilt scan so the report shows username chips even after a restart: prefer the
    # persisted clean real-username list, else the sidecar aliases, else the handle. Without this the
    # fresh ScanJob has an empty handle → build_report_live's chip source is empty → zero chips.
    cand.created = (side or {}).get("created") or cand.created
    with SESSIONS_LOCK:
        kept = _EVICTED.get(slug)
    if kept and kept[2]:
        cand.scan = kept[2]
    cand.scan.handle = cand.handle
    cand.scan.aliases = (_real_aliases_for(prefix) or list(cand.aliases)
                         or ([cand.handle] if cand.handle else []))
    fresh = False
    evicted = 0
    with SESSIONS_LOCK:
        sess = SESSIONS.get(slug)
        if sess is None:
            if slug in _DELETING or not _has_artifacts(prefix):
                return None
            SESSIONS[slug] = cand
            _EVICTED.pop(slug, None)
            evicted = session_gc()
            sess = cand
            fresh = True
        else:
            sess.last_used = time.time()
    if evicted:
        _maybe_trim_allocator()
    if sess.readonly and not sess._hydrated:
        _hydrate_session(sess)
        with SESSIONS_LOCK:
            if SESSIONS.get(slug) is not sess:
                return None
    # a report from before the Mega search gets it on its first opening (deduped + bounded)
    if fresh and sess.scan.aliases and not os.path.exists(_mega_path(prefix)):
        _start_mega_once(prefix, sess.scan.aliases, lambda: not sess._deleted)
    return sess


_URLISH = re.compile(r"^(?:https?://|www\.)|^[\w.-]+\.[a-z]{2,}/", re.I)


def clean_handle(s: str) -> str:
    """'@https://onlyfans.com/creatorw' / 'instagram.com/creator.w/reels' → the bare
    username ('creatorw' / 'creator.w'). Anything URL-ish collapses to the FIRST path
    segment (that's the username on OF/IG/X/TikTok); a plain handle passes through untouched, so
    'jane.doe' stays 'jane.doe'. The URL itself is dropped — it's not a usable name variant."""
    s = (s or "").strip().lstrip("@").strip()
    if _URLISH.match(s):
        parts = [p for p in re.sub(r"[?#].*$", "", s).split("//")[-1].split("/") if p]
        s = parts[1] if len(parts) > 1 else (parts[0] if parts else "")
    return s.lstrip("@").strip()


def session_start(handle, aliases, no_cse=False, no_variations=False):
    """Mint a new slug, create its session, wipe + start the two-phase live scan and its producer.
    Returns (slug, error). error='busy' → the global concurrency cap (MAX_LIVE_SCANS) is hit.
    no_cse / no_variations are the scan form's opt-out switches (see ScanJob.start)."""
    if not _SCAN_SLOTS.acquire(blocking=False):
        return None, "busy"
    started = False                          # once True, the scan OWNS the slot (releases in _run)
    try:
        slug = secrets.token_urlsafe(9)
        while not SLUG_RE.match(slug) or slug in SESSIONS:
            slug = secrets.token_urlsafe(9)
        sess = LiveSession(slug, handle=handle, aliases=aliases)
        with SESSIONS_LOCK:
            ev = session_gc()
            SESSIONS[slug] = sess
        if ev:
            _maybe_trim_allocator()
        _persist_session(sess)
        def _on_release():
            try:
                _SCAN_SLOTS.release()
            finally:
                sess._wake.set()

        started = sess.scan.start(handle, aliases, sess.prefix,
                                  on_done=lambda pfx: _finalize_session(sess),
                                  on_release=_on_release,
                                  no_cse=no_cse, no_variations=no_variations)
        if not started:
            return None, "already running"
        try:
            sess.ensure_producer()           # producer failure must NOT drop the scan-owned slot
        except Exception:
            pass
        return slug, ""
    finally:
        if not started:                      # scan never took the slot → release exactly once here
            _SCAN_SLOTS.release()


def _finalize_session(sess):
    """Clean finish — rebuild the visual catalog from the scan's own artifacts."""
    try:
        sess.assets_dir = _assets_dir_for(sess.prefix)
        cat_sig = _catalog_roots_sig(sess.assets_dir, sess.prefix)
        sess.hub.set_assets(build_catalog(sess.assets_dir, sess.prefix))
        sess._hydrated_cat_sig = cat_sig
        sess.hub._wall_keep_cache.clear()
    except Exception:
        pass


LANDING = LiveSession("", handle="")            # shared idle 0-state for the bare landing page


# ── producers ────────────────────────────────────────────────────────────────
def interleave(records):
    """Round-robin media across domains so the whole grid grows together, not one bar at a time."""
    lanes = []
    for r in records:
        seq = [(r["domain"], u, kind_of(u)) for u in r["media"]]
        seq += [(r["domain"], u, "page") for u in r["pages"]]
        if seq:
            lanes.append(seq)
    i = 0
    while lanes:
        lane = lanes[i % len(lanes)]
        yield lane.pop(0)
        if not lane:
            lanes.remove(lane)
        else:
            i += 1


def producer_replay(hub: Hub, path: str, rate: float):
    records = load_crawl(path)
    total = sum(len(r["media"]) + len(r["pages"]) for r in records)
    hub.mode = "replay"
    hub.source = os.path.basename(path)
    hub.set_status(f"replaying {total} leaks @ ~{int(rate)}/s")
    delay = 1.0 / max(1.0, rate)
    for domain, url, kind in interleave(records):
        hub.emit(domain, url, kind)
        # small jitter + occasional burst so the stream looks alive, not metronomic
        time.sleep(delay * random.uniform(0.3, 1.6))
    hub.finish()


def _feed_sample(rep: dict, cap: int = 240):
    """Round-robin links across domains so the live feed shows a spread, not one domain's dump."""
    lanes = [list(rep["by_domain"].get(d["domain"], [])) for d in rep["domains"]]
    lanes = [[dict(x, domain=d["domain"]) for x in lane]
             for d, lane in zip(rep["domains"], lanes) if lane]
    out, i = [], 0
    while lanes and len(out) < cap:
        lane = lanes[i % len(lanes)]
        out.append(lane.pop(0))
        if not lane:
            lanes.remove(lane)
        else:
            i += 1
    return out


import glob as _glob


def _cleanup_scan_tmps(prefix: str):
    """Remove leftover *.tmp* scratch files and transient root alias copies after a scan stops."""
    if not prefix:
        return
    base = os.path.basename(prefix)
    patterns = (
        os.path.join(HERE, f"{prefix}*.tmp.*"),
        os.path.join(HERE, f"{prefix}*.tmp"),
        os.path.join(HERE, f"{prefix}_gallery_imgs", "*.tmp"),
        os.path.join(HERE, f"{prefix}_gallery_imgs", "*.tmp.*"),
        os.path.join(HERE, f"{prefix}_images", "*.tmp"),
        os.path.join(HERE, f"{prefix}_images", "*.tmp.*"),
        os.path.join(HERE, f"{prefix}_images_cse", "*.tmp"),
        os.path.join(HERE, f"{prefix}_images_cse", "*.tmp.*"),
        os.path.join(HERE, "exports", f"{prefix}_latest", "*.tmp"),
        os.path.join(HERE, "exports", f"{prefix}_latest", "*.tmp.*"),
        os.path.join(HERE, "campaigns", base, "*.tmp"),
        os.path.join(HERE, "campaigns", base, "*.tmp.*"),
        os.path.join(HERE, "campaigns", base, "triage", "*.tmp"),
        os.path.join(HERE, "campaigns", base, "triage", "*.tmp.*"),
        os.path.join(HERE, "campaigns", base, f"{base}_gallery_imgs", "*.tmp"),
        os.path.join(HERE, "campaigns", base, f"{base}_gallery_imgs", "*.tmp.*"),
        os.path.join(HERE, "campaigns", base, f"{base}_images", "*.tmp"),
        os.path.join(HERE, "campaigns", base, f"{base}_images", "*.tmp.*"),
    )
    for pat in patterns:
        for p in _glob.glob(pat):
            try:
                os.remove(p)
            except OSError:
                pass
    # pipeline_steps._ensure_alias_file materializes a root <base>-aliases.txt copy solely for slug_triage
    if base.startswith("webscan_") and os.path.dirname(prefix):
        try:
            os.remove(os.path.join(HERE, f"{base}-aliases.txt"))
        except OSError:
            pass


def _wipe_webscan_scratch(prefix: str):
    """Delete every artifact a prior scan left for this webscan_<slug> scratch prefix (crawl
    checkpoints, slug cache, cse/gallery, DMCA export) so a NEW scan starts genuinely from scratch —
    the crawler re-discovers everything live, never resurfacing stale/cached data. GUARDED to the
    webscan_ namespace so it can never touch a real campaign."""
    base = os.path.basename(prefix)
    if not base.startswith("webscan_"):
        return
    scan_root = os.path.join(HERE, os.path.dirname(prefix))   # webscans/ (or repo root for legacy prefixes)
    targets = []
    for pat in (f"{base}.*", f"{base}-*", f"{base}_*"):
        targets += _glob.glob(os.path.join(scan_root, pat))
    targets += [os.path.join(HERE, f"{base}-aliases.txt"),      # root alias copy from pipeline_steps._ensure_alias_file
                os.path.join(HERE, "campaigns", base),           # campaign dir is basename-keyed
                os.path.join(HERE, "exports", f"{prefix}_latest")]  # export_dmca keys the dir on the FULL --slug (=prefix)
    targets += _glob.glob(os.path.join(_disk_thumb_dir(), f"{base}-*"))
    for p in targets:
        try:
            if os.path.islink(p) or os.path.isfile(p):
                os.remove(p)
            elif os.path.isdir(p):
                import shutil
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass


def _slug_tokens(s: str) -> str:
    """URL/filename → its alnum-lowercased slug, so 'jane%20doee' and 'janedoee-full-nude.jpg'
    both reduce to a form that contains the handle token 'janedoee'."""
    from urllib.parse import unquote
    return re.sub(r"[^a-z0-9]", "", unquote(s or "").lower())


def _handle_tokens(prefix: str) -> set:
    """The creator's handle + aliases as alnum slugs (≥4 chars) — the KEEP signal the wall filters on."""
    return {t for t in (_slug_tokens(a) for a in _aliases_for(prefix)) if len(t) >= 4}


# The wall applies the SAME real-leak filter clean_crawl applies after the crawl, so it streams only
# leaks that survive (no RTA/ASACP badges, site chrome, or other-creator catch-all domains). Reusing
# clean_crawl's own predicates keeps a single source of truth. Guarded so a missing module never
# breaks the live site (falls back to a light theme/handle filter).
try:
    import clean_crawl as _CLEAN
    from netloc import registrable_domain as _regdom
    _HAVE_CLEAN = True
except Exception:
    _HAVE_CLEAN = False

# Locale-mirror expansion for the downloadable / emailed link set. Reuse the curated, live-verified
# host map in export_dmca (single source of truth) so the stream's exported links match the report's:
# every confirmed PAGE url also yields its per-locale mirrors (leakgallery.com/it/…, es.fapeza.com/…),
# each a separately-indexed page and thus a separate takedown URL. No-op for any host not in the map
# (incl. cdn/media subdomains). Guarded so a missing module never breaks the live site.
try:
    from export_dmca import (locale_variants as _locale_variants,
                             LOCALE_PATH_HOSTS as _LOC_PATH_H,
                             LOCALE_SUB_HOSTS as _LOC_SUB_H)
    _LOCALE_HOSTS = set(_LOC_PATH_H) | set(_LOC_SUB_H)
except Exception:
    _LOCALE_HOSTS = set()

    def _locale_variants(_u):
        return []


def _dom_has_locales(dom: str) -> bool:
    if not _LOCALE_HOSTS or not dom:
        return False
    d = dom.lower()
    if d.startswith("www."):
        d = d[4:]
    if d in _LOCALE_HOSTS:
        return True
    parts = d.split(".")
    return len(parts) >= 3 and ".".join(parts[1:]) in _LOCALE_HOSTS


_NONALNUM_RE = re.compile(r"[^a-z0-9]")


def _fast_bad_url(u: str) -> bool:
    if not u:
        return True
    p = _urlsplit(u).path
    pl = p.lower()
    if "/search/" in pl or "/tags/" in pl or "/tag/" in pl:
        return True
    for t in _CLEAN.THEME_DIRS:
        if t in pl:
            return True
    fn = pl.rsplit("/", 1)[-1]
    for t in _CLEAN.THEME_FILES:
        if t in fn:
            return True
    seen_nums = None
    for s in p.split("/"):
        if s and s.isascii() and s.isdigit():
            if seen_nums is None:
                seen_nums = {s}
            elif s in seen_nums:
                return True
            else:
                seen_nums.add(s)
    return False


def _fast_carries_handle(u: str, tokens: set) -> bool:
    if not tokens:
        return False
    pl = _urlsplit(u).path.lower()
    for t in tokens:
        if t and t in pl:
            return True
    np = _NONALNUM_RE.sub("", pl)
    return any(t and t in np for t in tokens)

# Chrome / icon / thumbnail junk that even clean_crawl keeps (it only names a few theme files), but is
# obviously NOT a leaked photo: favicons, app icons, flag icons, sprites, og-images, and tiny NNpx
# preview thumbnails (e.g. picazor's `35px_…`, `tpd-b-24px.png`). Matched on the media URL.
_JUNK_MEDIA_RE = re.compile(
    r"(android-chrome|apple-touch|mstile|safari-pinned|favicon|/icons?/|/flags?/|"
    r"\b\d{1,3}px[-_.]|opengraph|og[-_]image|/placeholder|/sprite|[-_/]logo[-_.]|[-_/]banner[-_.]|"
    r"/ads?/|1x1\.|/pixel|/blank|/spacer)", re.I)
_FLAG_ICON_RE = re.compile(r"^[a-z]{2}\.(png|gif|svg|webp)$", re.I)

# Domains blocked from the WALL only (the report/export still counts them): SEO-spam tubes that mint
# filenames from the SEARCH TERM but serve generic content (redwap), and reverse-image / face-search
# engines that return LOOK-ALIKE other creators (picazor) — neither is a real leak host for HER, and no
# URL heuristic can tell. Extend via fake_aggregators.txt (one registrable domain / line).
_WALL_BLOCK_BUILTIN = {"redwap-xxx.com", "redwap.me", "redwap.sex", "redwap.porn", "redwap.xxx",
                       "redwap.tv", "redwap.pics", "picazor.com", "fapfolder.club"}


def _load_wall_block() -> set:
    doms = set(_WALL_BLOCK_BUILTIN)
    p = os.path.join(HERE, "fake_aggregators.txt")
    try:
        with open(p, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.split("#", 1)[0].strip().lower()
                if ln:
                    doms.add(ln)
    except OSError:
        pass
    return doms


_WALL_BLOCK = _load_wall_block()


def _is_junk_media(u: str) -> bool:
    fn = u.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1].lower()
    return bool(_FLAG_ICON_RE.match(fn) or _JUNK_MEDIA_RE.search(u))


_SIZE_SUFFIX_RE = re.compile(r"-\d{2,4}x\d{2,4}(\.[a-z0-9]+)$", re.I)


def _base_image_id(u: str) -> str:
    """The image's identity IGNORING WordPress/responsive size variants — 'Pics-235-100x100.png',
    '…-150x150.png', '…-603x600.png' all reduce to the same id, so the same leaked photo served in
    4 thumbnail sizes counts (and shows) ONCE. Normalized (no scheme/query/host-case)."""
    s = _norm_media(u)
    return _SIZE_SUFFIX_RE.sub(r"\1", s) if "-" in s else s


def _dedup_size_variants(urls: list) -> list:
    """Collapse size variants of the same image, keeping the LARGEST (so the wall shows the full
    photo, not the 100x100 thumbnail). Order-stable on first appearance of each base id."""
    def area(u):
        q0 = u.split("?", 1)[0]
        if "-" not in q0:
            return 1 << 30
        m = _SIZE_SUFFIX_RE.search(q0)
        if not m:
            return 1 << 30                                   # no size suffix = assume full-size
        w, h = re.findall(r"\d{2,4}", m.group(0))[:2]
        return int(w) * int(h)
    best, order = {}, []
    for u in urls:
        b = _base_image_id(u)
        if b not in best:
            order.append(b)
            best[b] = u
        elif area(u) > area(best[b]):
            best[b] = u
    return [best[b] for b in order]


def _wall_keep_media(r: dict, tokens: set) -> list:
    """The subset of a crawl record's media that is a REAL leak worth flashing on the wall. Layers:
      1. block-list SEO-spam tubes outright (redwap-style filename-lies);
      2. drop clean_crawl trap/aggregator/theme URLs + chrome/icon/tiny-thumbnail junk (favicons,
         app icons, `35px_…` previews) — even on hashed hosts, so picazor's icon dump is gone;
      3. catch-all: drop the whole domain if ≥25 media but <15% carry the handle (unless a known
         hashed-CDN re-upload host). This is what removes the 'crappy images' the raw crawl surfaces."""
    dom = (r.get("domain") or "").lower()
    media = r.get("media") or []
    if not _HAVE_CLEAN:
        return [u for u in media if not _is_junk_media(u)]
    try:
        reg = _regdom("http://" + dom) or dom
    except Exception:
        reg = dom
    if dom in _WALL_BLOCK or reg in _WALL_BLOCK:
        return []
    media = [u for u in media if not _fast_bad_url(u) and not _is_junk_media(u)]
    if not media:
        return []
    if dom not in _CLEAN.HASHED_HOSTS and reg not in _CLEAN.HASHED_HOSTS and len(media) >= 12:
        hits = [u for u in media if _fast_carries_handle(u, tokens)]
        if len(hits) / len(media) < 0.15:                          # catch-all: other-creator / junk domain
            return []
    return _dedup_size_variants(media)                             # 4 thumbnail sizes of one leak → 1 (largest)


def _stream_new_media(hub: Hub, prefix: str, cap: int = 90, per_domain: int = 4):
    """Emit newly-discovered crawl media to the live wall/feed so real leak images appear the moment
    the crawler finds them. Real-time de-dup so the wall shows ONLY leaks that survive:
      (1) junk/block filter (_wall_keep_media) drops chrome/icons + SEO-spam + other-creator domains;
      (2) content de-dup on the BASE image id — collapses http/https, query-param, mirror, AND
          WordPress size variants (100x100/150x150/…603x600 of one photo → one), keeping the largest;
      (3) round-robin across domains with a per-emit per-domain cap, so no single domain floods the
          20-tile wall (the redwap/picazor dump problem)."""
    cp = _newest_crawl(prefix)
    if not cp:
        return 0
    tokens = frozenset(_handle_tokens(prefix))
    old, wcache = hub._wall_keep_cache, {}              # rebuilt each call: entries gone from the crawl are dropped
    hub._wall_keep_cache = wcache
    nth: dict = {}
    lanes = []
    for r in load_crawl(cp):
        media = r.get("media") or ()
        if not media:
            continue
        dom = r["domain"]
        # not the list position: the crawler re-sorts its checkpoint by size every time a site finishes
        ckey = (dom, nth.get(dom, 0))
        nth[dom] = ckey[1] + 1
        m_tup = tuple(media)
        ent = old.get(ckey)
        if ent is not None and ent[0] == tokens and ent[1] == m_tup:
            keep, start_i = ent[2], ent[3]
            wcache[ckey] = ent
        else:
            keep = _wall_keep_media(r, tokens)          # clean-parity: real leaks only, junk domains out
            start_i = 0
            wcache[ckey] = [tokens, m_tup, keep, 0]
        if not keep or start_i >= len(keep):
            continue
        q = []
        seen_nk = set()
        scan_i = start_i
        while scan_i < len(keep):
            u = keep[scan_i]
            if u in hub._seen:
                if not q:
                    start_i = scan_i + 1
                scan_i += 1
                continue
            nk = _base_image_id(u)
            if not nk or nk in hub._seen_norm or nk in seen_nk:
                if not q:
                    start_i = scan_i + 1
                scan_i += 1
                continue
            seen_nk.add(nk)
            q.append((u, nk))
            scan_i += 1
            if len(q) >= per_domain:
                break
        wcache[ckey][3] = start_i
        if q:
            lanes.append([dom, q, 0])                   # [domain, queue, emitted-this-call]
    batch = []
    seen_batch = set()
    n = i = 0
    while lanes and n < cap:
        lane = lanes[i % len(lanes)]
        dom, q = lane[0], lane[1]
        u, nk = q.pop(0)
        if nk not in hub._seen_norm and u not in hub._seen and u not in seen_batch:
            hub._seen_norm.add(nk)
            seen_batch.add(u)
            batch.append((dom, u, kind_of(u)))
            n += 1
            lane[2] += 1
        # drop the lane when its queue is empty OR it has hit the per-domain cap for this call
        if not q or lane[2] >= per_domain:
            lanes.pop(i % len(lanes))
        else:
            i += 1
    return hub.emit_many(batch, count=False) if batch else 0


def producer_session(sess, poll: float = 1.5):
    """Per-session live report loop: reads THIS session's growing crawl checkpoint + artifacts and
    keeps its Hub current — counts climb, real leak images stream to the wall (deduped) the instant
    the crawler finds them, and the visual catalog (screenshots + Google/CSE) fills in as the
    pipeline produces it. Bound to ONE slug, so many sessions run independently. Exits once the scan
    is done AND nobody is watching (frees the thread for GC; a later /s/<slug> visit relaunches it
    from disk via session_get → ensure_producer)."""
    hub, prefix = sess.hub, sess.prefix
    hub.mode = "report"
    cur_a = hub.assets or {}
    last_asset_sig = (len(cur_a.get("gallery", ())), len(cur_a.get("cse", ())),
                      len(cur_a.get("grids", ())), len(cur_a.get("linkcards", ())),
                      len(cur_a.get("gimages", ()))) if any(cur_a.values()) else None
    last_disk_sig = getattr(sess, "_hydrated_sig", None)
    last_cat_sig = getattr(sess, "_hydrated_cat_sig", None)
    last_rep = hub.report if last_disk_sig is not None else None
    drained_sig = None
    idle_rounds = 0
    while not sess._deleted and not sess._evicted and not hub.closed:
        scan = sess.scan
        disk_sig = _session_disk_sig(sess.assets_dir, prefix, scan)
        if disk_sig != last_disk_sig or last_rep is None:
            rep = build_report_live(sess.assets_dir, prefix, scan)
            hub.source = (f"live crawl · {prefix}" if prefix else "(no scan yet)")
            hub.set_report(rep, _feed_sample(rep))
            last_disk_sig = sess._hydrated_sig = disk_sig
            last_rep = rep
            if scan.running:
                hub.set_status(f"scanning @{scan.handle} — {scan.status} · "
                               f"{rep['total']:,} links / {len(rep['domains'])} sites so far")
            elif rep["total"]:
                hub.set_status(f"{rep['likely']:,} likely · {rep['possible']:,} possible · "
                               f"{len(rep['domains'])} sites · {rep['direct_media']:,} direct media")
            else:
                hub.set_status("no scan yet — start a deep scan to begin")
        # stream freshly-found leak media to the wall until everything in this checkpoint is sent
        if prefix and scan.running and last_rep.get("phase") == "scanning" and disk_sig != drained_sig:
            if not _stream_new_media(hub, prefix, cap=200):
                drained_sig = disk_sig       # a pass sends a few per site: only an empty one means all sent
        elif not scan.running and hub._wall_keep_cache:
            hub._wall_keep_cache.clear()
        # keep the visual catalog fresh only when its stat signature changes (0 file opens when idle)
        if prefix:
            try:
                cat_sig = _catalog_roots_sig(sess.assets_dir, prefix)
                if cat_sig != last_cat_sig:
                    cat = build_catalog(sess.assets_dir, prefix)
                    last_cat_sig = sess._hydrated_cat_sig = cat_sig
                    sig = (len(cat["gallery"]), len(cat["cse"]), len(cat["grids"]),
                           len(cat["linkcards"]), len(cat["gimages"]))
                    if sig != last_asset_sig:
                        hub.set_assets(cat)
                        last_asset_sig = sig
            except Exception:
                pass
        running = bool(scan.running)
        active = running or sess.viewers > 0
        idle_rounds = 0 if active else idle_rounds + 1
        if idle_rounds >= 1:                 # done + unwatched → final refresh already ran, exit promptly
            if hub._wall_keep_cache:
                hub._wall_keep_cache.clear()
            with SESSIONS_LOCK:
                ev = session_gc()
            if ev:
                _maybe_trim_allocator()
            return
        if running:
            sleep_s = 0.15 if hub.total == 0 else min(poll, 0.5)
        else:
            sleep_s = min(poll * 2, 5.0)
        if sess._wake.wait(sleep_s):
            sess._wake.clear()
            if sess._deleted or sess._evicted or hub.closed:
                return


def producer_watch(hub: Hub, paths, poll: float, replay_fallback: str, rate: float,
                   demo_fallback: bool, catch_up: bool = False):
    """Poll one or more growing crawl checkpoints forever and emit each poll's NEW leaks.

    Stays patient: if started BEFORE the scan, it waits (status shows 'waiting') and picks the
    stream up the moment the scan writes its first checkpoint. Only if --demo-fallback is set and
    nothing appears in ~20s does it replay the bundled crawl instead (to prove the plumbing).

    By default, content that ALREADY exists in a watched file at launch is baselined (counted as
    seen, not streamed), so pointing at a stale checkpoint doesn't dump thousands of old leaks —
    only leaks discovered from now on grow the site. Pass catch_up=True to stream the backlog too."""
    if isinstance(paths, str):
        paths = [paths]
    hub.mode = "watch"
    hub.source = " | ".join(dict.fromkeys(paths))   # distinct rel-paths (root vs campaigns/…)
    if not catch_up:
        base = 0
        for p in paths:
            if os.path.exists(p):
                urls = [u for r in load_crawl(p) for u in (r["media"] + r["pages"])]
                hub.seed_seen(urls)
                base += len(urls)
        if base:
            hub.set_status(f"baselined {base} existing leaks — streaming only new discoveries …")
    hub.set_status("waiting for the deep scan to write its first checkpoint …")
    waited = 0.0
    last_sizes: dict[str, int] = {}
    stale = 0
    while True:
        emitted_before = hub.seq
        active = None
        for path in paths:
            if not os.path.exists(path):
                continue
            for r in load_crawl(path):
                for u in r["media"]:
                    hub.emit(r["domain"], u, kind_of(u))
                for u in r["pages"]:
                    hub.emit(r["domain"], u, "page")
            try:
                sz = os.path.getsize(path)
            except OSError:
                sz = -1
            if sz != last_sizes.get(path):
                active = os.path.basename(path)
            last_sizes[path] = sz
        grew = hub.seq > emitted_before
        stale = 0 if (grew or active) else stale + 1
        waited += poll
        if hub.seq == 0:
            if demo_fallback and waited >= 20 and os.path.exists(replay_fallback):
                hub.set_status("no live scan yet — replaying bundled crawl to test the stream")
                return producer_replay(hub, replay_fallback, rate)
            hub.set_status(f"waiting for the deep scan … ({int(waited)}s)")
        else:
            live = grew or active or stale <= 2
            hub.set_status(f"{hub.total} media / {len(hub.domains)} domains"
                           + (f" · live ({active})" if live and active else
                              " · live" if live else " · idle (scan paused?)"))
        time.sleep(poll)


def _safe_inline_json(obj) -> bytes:
    """Serialize JSON safe to embed inside a <script type="application/json"> tag."""
    return (json.dumps(obj, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .encode("utf-8"))


_SPLIT_BLOCK_RE = re.compile(r"/\*@split:([a-z0-9_]+)\*/(.*?)/\*@end:\1\*/", re.S)
_HEX6_RE = re.compile(r"#([0-9a-fA-F])\1([0-9a-fA-F])\2([0-9a-fA-F])\3\b")
_STALE_STATIC_RE = re.compile(r"^([a-z_]+)\.[0-9a-f]{8,16}\.(js|css)$")


def _extract_splits(src: str):
    parts: dict[str, list[str]] = {}

    def _take(m):
        parts.setdefault(m.group(1), []).append(m.group(2))
        return "\n"

    base = _SPLIT_BLOCK_RE.sub(_take, src)
    return base, {k: "\n".join(v) for k, v in parts.items()}


def _minify_css(css: str) -> str:
    s = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    # Protect quoted strings (e.g. content:'...') before whitespace compaction
    strs: list[str] = []

    def _hold(m):
        strs.append(m.group(0))
        return f"\x00S{len(strs) - 1}\x00"

    s = re.sub(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"", _hold, s)
    s = re.sub(r"\s+", " ", s)
    # Math functions need their spaces round + and - and the unit of 0px: calc(100% + 0px)
    s = re.sub(r"\b(?:calc|clamp|min|max)\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)", _hold, s)
    # Never strip space BEFORE ':' in selectors (e.g. 'body.phase-idle :is(...)')!
    s = re.sub(r"\s*([{};,>+~])\s*", r"\1", s)
    s = re.sub(r":\s+", ":", s)

    def _decl(m):
        body = re.sub(r"\s*:\s*", ":", m.group(1))
        return "{" + body.rstrip(";") + "}"

    while True:
        s2 = re.sub(r"\{([^{}]*)\}", _decl, s)
        if s2 == s:
            break
        s = s2
    s = _HEX6_RE.sub(r"#\1\2\3", s)
    s = re.sub(r"(?<![\d.])0px\b", "0", s)
    s = re.sub(r"(?<![\d.])0(\.\d+)", r"\1", s)
    for idx, st in reversed(list(enumerate(strs))):
        s = s.replace(f"\x00S{idx}\x00", st)
    return s.strip()


_JS_REGEX_BEFORE = set("=(,[!&|?:;{}~^+-*%<>")
_JS_REGEX_KW = frozenset({
    "return", "case", "throw", "in", "of", "typeof", "void",
    "delete", "new", "yield", "await", "else", "do",
})
_JS_NO_SPACE = set("{}()[];,:?=<>!&|*/^~")
_JS_STMT_START = frozenset({
    "else", "catch", "finally", "while", "function", "async",
    "const", "let", "var", "if", "for", "try", "switch", "return",
})


def _minify_js(code: str) -> str:
    out: list[str] = []
    i, n = 0, len(code)
    prev_tok = ""
    while i < n:
        c = code[i]
        if c == "/" and i + 1 < n and code[i + 1] == "/":
            i += 2
            while i < n and code[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and code[i + 1] == "*":
            j = code.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in ("'", '"'):
            q, j = c, i + 1
            while j < n:
                if code[j] == "\\":
                    j += 2
                elif code[j] == q:
                    j += 1
                    break
                else:
                    j += 1
            tok = code[i:j]
            out.append(tok)
            prev_tok = tok
            i = j
            continue
        if c == "`":
            j, depth = i + 1, 0
            while j < n:
                ch = code[j]
                if ch == "\\":
                    j += 2
                elif ch == "`" and depth == 0:
                    j += 1
                    break
                elif ch == "$" and j + 1 < n and code[j + 1] == "{":
                    depth += 1
                    j += 2
                elif ch == "{" and depth > 0:
                    depth += 1
                    j += 1
                elif ch == "}" and depth > 0:
                    depth -= 1
                    j += 1
                elif ch in ("'", '"') and depth > 0:
                    q2 = ch
                    j += 1
                    while j < n:
                        if code[j] == "\\":
                            j += 2
                        elif code[j] == q2:
                            j += 1
                            break
                        else:
                            j += 1
                else:
                    j += 1
            tok = code[i:j]
            out.append(tok)
            prev_tok = tok
            i = j
            continue
        if c == "/" and (not prev_tok or prev_tok in _JS_REGEX_KW or prev_tok[-1] in _JS_REGEX_BEFORE):
            j, in_cls = i + 1, False
            while j < n:
                ch = code[j]
                if ch == "\\":
                    j += 2
                elif ch == "[":
                    in_cls = True
                    j += 1
                elif ch == "]":
                    in_cls = False
                    j += 1
                elif ch == "/" and not in_cls:
                    j += 1
                    while j < n and code[j].isalpha():
                        j += 1
                    break
                else:
                    j += 1
            tok = code[i:j]
            out.append(tok)
            prev_tok = tok
            i = j
            continue
        if c in " \t\r\n":
            has_nl = False
            while i < n and code[i] in " \t\r\n":
                if code[i] == "\n":
                    has_nl = True
                i += 1
            if out and out[-1] not in (" ", "\n"):
                out.append("\n" if has_nl else " ")
            elif out and out[-1] == " " and has_nl:
                out[-1] = "\n"
            continue
        if c.isalnum() or c in "_$":
            j = i + 1
            while j < n and (code[j].isalnum() or code[j] in "_$"):
                j += 1
            tok = code[i:j]
            out.append(tok)
            prev_tok = tok
            i = j
            continue
        out.append(c)
        prev_tok = c
        i += 1

    res: list[str] = []
    for idx, tok in enumerate(out):
        if tok == " ":
            p = res[-1] if res else ""
            nx = out[idx + 1] if idx + 1 < len(out) else ""
            if not p or not nx:
                continue
            if p[-1] in _JS_NO_SPACE or nx[0] in _JS_NO_SPACE:
                if not ((p[-1] == nx[0] and p[-1] in "+-/") or (p[-1] == "/" and nx[0] == "*")):
                    continue
            if p[-1] in "+-" and nx[0] not in "+-":
                continue
            if nx[0] in "+-" and p[-1] not in "+-":
                continue
        elif tok == "\n":
            p = res[-1] if res else ""
            nx = out[idx + 1] if idx + 1 < len(out) else ""
            if not p or not nx:
                continue
            if p in ("{", ";", ",", "(", "[", ":", "?", "=") or nx in ("}", ")", "]", ";", ",", "."):
                continue
            if p == "}" and (nx in _JS_STMT_START or nx in (")", ";", ",")):
                continue
        if tok == ";":
            k = idx + 1
            while k < len(out) and out[k] in (" ", "\n"):
                k += 1
            if k < len(out) and out[k] == "}":
                continue
        res.append(tok)
    return "".join(res)


_JS_MANGLE_SYMS = (
    "renderSiteShotGrids", "refreshAssetsIfGrew", "maybeShowCardPopup", "maybeAutoSaveCard",
    "ensureReplayMedia", "renderDomainLinks", "renderGoogleDeep", "renderGoogleAlso",
    "renderLiveSiteTiles", "resetReportTiles", "renderHeroFaces", "seedWallFromCSE",
    "scheduleSiteShot", "loadDomainLinks", "renderCseShots", "renderSessions",
    "gMasonryPanel", "buildWallTile", "evidenceTiles", "copyExportLinks",
    "sendMailLinks", "copyShareLink", "renderGroups", "renderShots",
    "renderBars", "renderTop", "renderMega", "renderChips", "renderDM",
    "applyReport", "applyAssets", "feedSiteShot", "domFilesFor", "addWallTile",
    "addWallImg", "renderedShots", "sendChatInto", "chatContext", "loadSessions",
    "copyLinks", "loadExport", "renderCmd", "streamScan", "openStream",
    "initFeatures", "onSnapshot", "onAssets", "onBatch", "wireExport",
    "showShare", "shareLink", "setStatus", "setPhase", "enableDrag",
    "gWebPanel", "gMobHead", "fillPanel", "cseTiles", "orgRows",
    "topLinks", "cardThumbs", "showCardPop", "replayWants",
    "maybeReplay", "pushWall", "pumpWall", "pushFeed", "wallKey",
    "wallCount", "trimWall", "hostLink", "shortUrl", "checkMile",
    "setNum", "loadImg", "favFor", "hostOf", "openScan", "initChat",
    "copyText", "sessLink", "domRepImg", "addMsg", "sendChat",
    "_replayFetching", "_ssChunkTimer", "_cardAutoSaved", "_realShotDoms",
    "_assetsReady", "_exportWired", "_cardPopped", "_replayMedia",
    "_replayDone", "_replayNext", "_replayRest", "_topReplay", "_wallAt", "_wallSeeded", "_lastAssets", "_dropLiveTile",
    "_makeLinkLi", "_liveTiles", "_donePolls", "_replayKey",
    "_replayed", "_assetSig", "_gdeepSig", "_gdeepGen", "_heroSeen",
    "_ssStamps", "_ssPool", "_ssSeen", "_ssTimer", "_relTiles",
    "_addPanel", "_shotPill", "_wallSlot", "_wallPump", "_wallQ",
    "_lastRep", "_hidePop", "_sessSig", "_chatWired", "_stale",
    "_updProg", "domCount", "repPages", "featInit", "lastScan",
    "lastPulse", "wallSeen", "mileIdx", "chatBusy", "SCAN_OPTS",
    "HERO_FACES", "SS_MAXPANELS", "REPLAY_MEDIA_CAP", "WALL_MAX",
    "WALL_DRIP", "CSE_DRIP", "SS_PER", "SS_MIN", "MILES", "G_LOGO",
    "_IC_SIG", "_IC_WIFI", "_IC_BATT", "_IC_MAG", "_IC_MIC", "_IC_LENS", "_IC_BELL",
    "_byDom", "_doms", "_domSig", "_odoA", "_wasScan", "_pollId", "_pollTick", "_stopPoll", "_armPoll", "_maybeStopPoll",
    "_scanTimers", "_scanT", "_wireCancel", "_sGen", "_lastSeq", "_wallIn", "_scanAC", "_esDrop", "_canRep", "_isSD", "_flushLog", "_trimLog", "_logN", "LOG_CAP", "_ssHC", "PREF", "prefIx", "_wallMark",
    "_frOn", "_frRaf", "_schedCommit", "_flushFrame", "_flushNow", "_flushParts", "_flushScan", "_scanDirty", "_flushExp", "_flushFeed", "_flushWall", "_flushShots", "_tx", "_stW",
    "_pSt", "_pFeed", "_pWall", "_pShot", "_pAst", "_pEnd", "_pLog", "_pLogR", "_pScM", "_wSS", "_wGD", "_pPulse", "_pMile", "_pTst", "_pExp",
    "_barMap", "_grpMap", "_topMap", "_barsSig", "_grpSig", "_topSig", "_galsoSig", "_megaSig", "_progSig", "_wallCnt",
    "_gdeepRows", "_gdeepNext", "_gdeepNP", "_gdeepH", "_gdeepRep",
    "_inV", "_visIO", "_tileIO", "_panIO", "_syncVis", "_initVis",
    "_imgC", "_fitCv", "_cardUrl", "_fitThumb", "_hydPanel", "_revealEl", "_revealAll", "_isRev", "_setBlur", "_hasCv", "_bmpBlur", "_fullSrc", "_revU",
    "_ldCSS", "_ldJS", "_need", "_get", "_auto", "_form", "_idleForm", "_reload", "_restore", "_KEEP", "_RETRY", "_svg", "_BL", "_ld", "_rl",
    "PHASE", "REPLAY", "PREFIX", "optOn", "buildCard", "assetSig",
)


def _mangle_js_idents(code: str, smap: dict) -> str:
    """Token-aware internal identifier minifier; never rewrites strings, regexes, .props, or keys."""
    out: list[str] = []
    i, n = 0, len(code)
    prev_tok = ""
    while i < n:
        c = code[i]
        if c in ("'", '"'):
            q, j = c, i + 1
            while j < n:
                if code[j] == "\\":
                    j += 2
                elif code[j] == q:
                    j += 1
                    break
                else:
                    j += 1
            tok = code[i:j]
            out.append(tok)
            prev_tok = tok
            i = j
            continue
        if c == "`":
            out.append("`")
            i += 1
            while i < n:
                ch = code[i]
                if ch == "\\":
                    out.append(code[i:i + 2])
                    i += 2
                elif ch == "`":
                    out.append("`")
                    i += 1
                    break
                elif ch == "$" and i + 1 < n and code[i + 1] == "{":
                    out.append("${")
                    i += 2
                    depth, j = 1, i
                    while j < n and depth > 0:
                        if code[j] == "\\":
                            j += 2
                        elif code[j] in ("'", '"'):
                            q2 = code[j]
                            j += 1
                            while j < n:
                                if code[j] == "\\":
                                    j += 2
                                elif code[j] == q2:
                                    j += 1
                                    break
                                else:
                                    j += 1
                        elif code[j] == "{":
                            depth += 1
                            j += 1
                        elif code[j] == "}":
                            depth -= 1
                            j += 1
                        else:
                            j += 1
                    out.append(_mangle_js_idents(code[i:j - 1], smap))
                    out.append("}")
                    i = j
                else:
                    out.append(ch)
                    i += 1
            prev_tok = "`"
            continue
        if c == "/" and (not prev_tok or prev_tok in _JS_REGEX_KW or prev_tok[-1] in _JS_REGEX_BEFORE):
            j, in_cls = i + 1, False
            while j < n:
                ch = code[j]
                if ch == "\\":
                    j += 2
                elif ch == "[":
                    in_cls = True
                    j += 1
                elif ch == "]":
                    in_cls = False
                    j += 1
                elif ch == "/" and not in_cls:
                    j += 1
                    while j < n and code[j].isalpha():
                        j += 1
                    break
                else:
                    j += 1
            tok = code[i:j]
            out.append(tok)
            prev_tok = tok
            i = j
            continue
        if c.isalpha() or c in "_$":
            j = i + 1
            while j < n and (code[j].isalnum() or code[j] in "_$"):
                j += 1
            tok = code[i:j]
            nxt = code[j] if j < n else ""
            if prev_tok != "." and not (nxt == ":" and prev_tok in ("{", ",")) and tok in smap:
                tok = smap[tok]
            out.append(tok)
            prev_tok = tok
            i = j
            continue
        out.append(c)
        if c not in " \t\r\n":
            prev_tok = c
        i += 1
    return "".join(out)


# The landing page is dead without its two entry files: retry them 3 times, then reload once (new hashes after a deploy).
_ENTRY_RETRY_JS = (
    "<script>function _lf(e,n){n=n||0;if(n>2){try{if(sessionStorage.lk_lf)return;sessionStorage.lk_lf=1}catch(x){return}"
    "return location.reload()}setTimeout(function(){var s=document.createElement(e.tagName);if(e.src)s.src=e.src;"
    "else{s.rel='stylesheet';s.href=e.href}s.onload=function(){try{delete sessionStorage.lk_lf}catch(x){}};"
    "s.onerror=function(){_lf(s,n+1)};document.head.appendChild(s)},400<<n)}</script>"
)


def _build_static_bundles(page_html: bytes) -> dict:
    """Split PAGE CSS & JS into content-hashed, pre-minified, pre-gzipped /static bundles."""
    text = page_html.decode("utf-8")
    m_css = re.search(r"<style>(.*?)</style>", text, re.S)
    m_js = re.search(r"<script>\n(.*?)\n</script>", text, re.S)
    if not (m_css and m_js):
        return {}
    css_base, css_parts = _extract_splits(m_css.group(1))
    js_core, js_parts = _extract_splits(m_js.group(1))

    # Build consistent 2-char short-name map across all JS bundles (prioritizing inline report+core frequency)
    rep_js_raw = js_core + js_parts.get("report", "")
    freq = sorted(_JS_MANGLE_SYMS, key=lambda s: (-rep_js_raw.count(s), -m_js.group(1).count(s)))
    _a = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    short_pool = [f"_{x}" for x in _a] + [f"${x}" for x in _a] + [f"_{x}{y}" for x in _a[:52] for y in _a]
    smap = {sym: short_pool[i] for i, sym in enumerate(freq)}

    files = {}
    urls = {}

    def _reg(name: str, ext: str, ctype: str, content: str):
        raw = content.encode("utf-8")
        h = hashlib.sha256(raw).hexdigest()[:8]
        key = f"{name}.{h}.{ext}"
        gz = gzip.compress(raw, compresslevel=9)
        files[key] = {"ctype": ctype, "raw": raw, "gz": gz if len(gz) < len(raw) else None, "etag": f'"{h}"'}
        urls[f"{ext}_{name}" if ext == "css" else name] = "/static/" + key

    c_base = _minify_css(css_base)
    c_parts = {k: _minify_css(v) for k, v in css_parts.items() if v.strip()}
    j_core = _mangle_js_idents(_minify_js(js_core), smap)
    j_parts = {k: _mangle_js_idents(_minify_js(v), smap) for k, v in js_parts.items() if v.strip()}

    # Landing entry bundle is external/cacheable; report & running inline minified entry CSS+JS
    # so cold /s/<slug> opens on slow-4G phones paint report + first image in 1 RTT (0 FOUC).
    _reg("landing", "css", "text/css; charset=utf-8", c_base + c_parts.get("landing", ""))
    _reg("landing", "js", "text/javascript; charset=utf-8", j_core + "\n" + j_parts.get("sessions", "") + "\n__boot()")

    # Lazy content-hashed immutable chunks (loaded on demand / interaction / 1.5s card popup)
    for k, v in c_parts.items():
        _reg(f"{k}_ext" if k in ("landing", "report") else k, "css", "text/css; charset=utf-8", v)
    for k, v in j_parts.items():
        _reg(f"{k}_ext" if k == "report" else k, "js", "text/javascript; charset=utf-8", v)

    def _umap(keys):
        return json.dumps({k.replace("_ext", ""): urls[k][8:] for k in keys if k in urls}, separators=(",", ":"))

    u_landing = _umap(("css_report_ext", "css_scan", "css_chat", "css_card", "css_actions", "report_ext", "scan", "card", "actions", "chat"))
    u_report = _umap(("css_landing_ext", "css_scan", "css_chat", "css_card", "css_actions", "sessions", "scan", "card", "actions", "chat"))
    u_running = _umap(("css_landing_ext", "css_chat", "css_card", "css_actions", "sessions", "card", "actions", "chat"))

    head_before_style = re.sub(
        r"<script>if\(/\^\\/s\\//\.test\(location\.pathname\)\)document\.documentElement\.classList\.add\('is-report'\);</script>\n?",
        "",
        text[:m_css.start()],
    )
    head_report_before = head_before_style.replace("<html lang=en>", "<html lang=en class=is-report>", 1)
    between_style_and_script = text[m_css.end():m_js.start()]
    after_script = text[m_js.end():]
    tail_end = after_script.replace("</body></html>", "", 1)

    landing_html = (
        head_before_style + _ENTRY_RETRY_JS
        + f'<link rel=stylesheet href="{urls["css_landing"]}" onerror="_lf(this)">'
        + f'<link rel=preload as=script href="{urls["landing"]}">'
        + between_style_and_script
        + f'<script>window.__U={u_landing}</script><script src="{urls["landing"]}" onerror="_lf(this)"></script>'
        + "</body></html>" + tail_end
    ).encode("utf-8")
    landing_gz = gzip.compress(landing_html, compresslevel=9)

    run_css = c_base + c_parts.get("report", "") + c_parts.get("scan", "")
    run_js_body = j_core + "\n" + j_parts.get("report", "") + "\n" + j_parts.get("scan", "")
    run_js = run_js_body + "\n__boot()"
    running_html = (
        head_report_before + f"<style>{run_css}</style>" + between_style_and_script
        + f"<script>window.__U={u_running};{run_js}</script>"
        + "</body></html>" + tail_end
    ).encode("utf-8")
    running_gz = gzip.compress(running_html, compresslevel=9)

    u_prefix = _umap(("css_chat", "css_card", "css_actions", "card", "actions", "chat"))
    prefix_html = (
        head_before_style
        + f"<style>{run_css}</style>"
        + f'<link rel=stylesheet href="{urls["css_landing_ext"]}">'
        + between_style_and_script
        + f'<script>window.__U={u_prefix};{run_js_body}</script>'
        + f'<script src="{urls["sessions"]}"></script><script>__boot()</script>'
        + "</body></html>" + tail_end
    ).encode("utf-8")
    prefix_gz = gzip.compress(prefix_html, compresslevel=9)

    rep_css = c_base + c_parts.get("report", "")
    rep_js = j_core + "\n" + j_parts.get("report", "") + "\n__boot()"
    rep_head = (head_report_before + f"<style>{rep_css}</style>" + between_style_and_script).encode("utf-8")
    boot_pre = rep_head + b'<script id="__init" type="application/json">'
    boot_mid = f"</script>\n<script>window.__U={u_report};{rep_js}</script>".encode("utf-8")
    boot_tail_plain = ("</body></html>" + tail_end).encode("utf-8")
    boot_assets_pre = b'<script id="__assets" type="application/json">'
    boot_assets_post = ("</script>\n<script>if(window.__bootAssets)window.__bootAssets();</script></body></html>" + tail_end).encode("utf-8")

    names = {k.split(".", 1)[0] for k in files} | {"report", "running"}
    return {
        "files": files,
        "names": names,
        "urls": urls,
        "landing_html": landing_html,
        "landing_gz": landing_gz,
        "running_html": running_html,
        "running_gz": running_gz,
        "prefix_html": prefix_html,
        "prefix_gz": prefix_gz,
        "boot_pre": boot_pre,
        "boot_mid": boot_mid,
        "boot_tail_plain": boot_tail_plain,
        "boot_assets_pre": boot_assets_pre,
        "boot_assets_post": boot_assets_post,
    }


# ── HTTP ─────────────────────────────────────────────────────────────────────
def make_handler(page_html: bytes):
    bundles = _build_static_bundles(page_html)
    static_files = bundles.get("files", {})
    static_names = bundles.get("names", set())
    if bundles:
        landing_html, landing_gz = bundles["landing_html"], bundles["landing_gz"]
        running_html, running_gz = bundles["running_html"], bundles["running_gz"]
        prefix_html, prefix_gz = bundles["prefix_html"], bundles["prefix_gz"]
        boot_pre = bundles["boot_pre"]
        boot_mid = bundles["boot_mid"]
        boot_tail_plain = bundles["boot_tail_plain"]
        boot_assets_pre = bundles["boot_assets_pre"]
        boot_assets_post = bundles["boot_assets_post"]
    else:
        page_html_gz = gzip.compress(page_html, compresslevel=6)
        landing_html, landing_gz = page_html, page_html_gz
        running_html, running_gz = page_html, page_html_gz
        prefix_html, prefix_gz = page_html, page_html_gz
        page_head, page_tail = page_html.split(b"<script>\n", 1)
        page_body_tail, page_end = page_tail.rsplit(b"</body></html>", 1)
        boot_pre = page_head + b'<script id="__init" type="application/json">'
        boot_mid = b"</script>\n<script>\n" + page_body_tail
        boot_tail_plain = b"</body></html>" + page_end
        boot_assets_pre = b'<script id="__assets" type="application/json">'
        boot_assets_post = b"</script>\n<script>if(window.__bootAssets)window.__bootAssets();</script></body></html>" + page_end
    _assets_ser_lock = threading.Lock()
    _assets_ser_cache: "collections.OrderedDict" = collections.OrderedDict()
    _json_cache_lock = threading.Lock()
    _sessions_cache = [None, None, b"[]", None]      # [sig, etag, raw_bytes, gz_bytes]
    _state_cache: "collections.OrderedDict" = collections.OrderedDict()
    _replay_cache: "collections.OrderedDict" = collections.OrderedDict()
    _domlinks_cache: "collections.OrderedDict" = collections.OrderedDict()
    _boot_lock = threading.Lock()
    _boot_cache: "collections.OrderedDict" = collections.OrderedDict()   # slug -> (init_json, asset_ver, raw_bytes, gz_bytes)
    _sse_cache_lock = threading.Lock()
    _sse_state_cache: "collections.OrderedDict" = collections.OrderedDict()
    _sse_batch_cache: "collections.OrderedDict" = collections.OrderedDict()
    _sse_snap_cache: "collections.OrderedDict" = collections.OrderedDict()
    _sse_slug_locks: "collections.OrderedDict" = collections.OrderedDict()

    def _slug_lock(slug: str) -> threading.Lock:
        with _sse_cache_lock:
            lk = _sse_slug_locks.get(slug)
            if lk is None:
                lk = threading.Lock()
                _sse_slug_locks[slug] = lk
                while len(_sse_slug_locks) > 64:
                    _sse_slug_locks.popitem(last=False)
            else:
                _sse_slug_locks.move_to_end(slug)
            return lk

    def _sse_sigs(sess):
        hub, sc = sess.hub, sess.scan
        with hub.cv:
            h_sig = (hub.seq, hub._ver, hub._asset_ver, hub.status, hub.done, hub._rep_id)
        with sc.cv:
            sc_sig = (sc.seq, sc.handle, sc.running, sc.status, sc.phase, sc.rc, sc.cmd)
        return h_sig, sc_sig, sc_sig[6]

    def _get_sse_state_bytes(sess, inc_cmd: bool) -> bytes:
        h_sig, sc_sig, _ = _sse_sigs(sess)
        ckey = (sess.slug, sess.hub.run_id, h_sig, sc_sig, inc_cmd)
        with _sse_cache_lock:
            hit = _sse_state_cache.get(ckey)
            if hit is not None:
                _sse_state_cache.move_to_end(ckey)
                return hit
        with _slug_lock(sess.slug):
            h_sig, sc_sig, _ = _sse_sigs(sess)
            ckey = (sess.slug, sess.hub.run_id, h_sig, sc_sig, inc_cmd)
            with _sse_cache_lock:
                hit = _sse_state_cache.get(ckey)
                if hit is not None:
                    _sse_state_cache.move_to_end(ckey)
                    return hit
            raw = json.dumps(
                sess.snapshot(slim=True, for_batch=True, include_cmd=inc_cmd),
                separators=(",", ":"),
            ).encode("utf-8")
            with _sse_cache_lock:
                _sse_state_cache[ckey] = raw
                _sse_state_cache.move_to_end(ckey)
                while len(_sse_state_cache) > 32:
                    _sse_state_cache.popitem(last=False)
            return raw

    def _get_sse_snap_bundle(sess):
        h_sig, sc_sig, _ = _sse_sigs(sess)
        run = sess.hub.run_id
        ckey = (sess.slug, run, h_sig, sc_sig)
        with _sse_cache_lock:
            hit = _sse_snap_cache.get(ckey)
            if hit is not None:
                _sse_snap_cache.move_to_end(ckey)
                return hit
        with _slug_lock(sess.slug):
            h_sig, sc_sig, _ = _sse_sigs(sess)
            ckey = (sess.slug, run, h_sig, sc_sig)
            with _sse_cache_lock:
                hit = _sse_snap_cache.get(ckey)
                if hit is not None:
                    _sse_snap_cache.move_to_end(ckey)
                    return hit
            ver_box, assets_box = [], []
            snap = sess.snapshot(_ver_out=ver_box, _assets_out=assets_box, slim=True)
            snap["assets_streamed"] = True
            s_seq = snap["seq"]
            s_ver = ver_box[0] if ver_box else 0
            ev_id = f"{run}:{s_seq}:{s_ver}".encode("ascii")
            # no id on the snapshot: a cut before the assets frame must not resume as "has everything"
            snap_frame = (
                b"event: snapshot\ndata: "
                + json.dumps(snap, separators=(",", ":")).encode("utf-8") + b"\n\n"
            )
            assets_init = assets_box[0] if assets_box else {}
            has_assets = any(assets_init.get(k) for k in ("gallery", "cse", "grids", "linkcards", "gimages"))
            assets_frame = (
                b"event: assets\nid: " + ev_id + b"\ndata: "
                + (json.dumps(assets_init, separators=(",", ":")).encode("utf-8") if has_assets else b"{}")
                + b"\n\n"
            )
            bundle = (snap_frame, assets_frame, s_seq, s_ver, (snap.get("scan") or {}).get("cmd", ""))
            with _sse_cache_lock:
                _sse_snap_cache[ckey] = bundle
                _sse_snap_cache.move_to_end(ckey)
                while len(_sse_snap_cache) > 8:
                    _sse_snap_cache.popitem(last=False)
            return bundle

    def _get_sse_batch_frame(sess, start_seq: int, evs: list, cur_seq: int, cur_ver: int, inc_cmd: bool) -> bytes:
        h_sig, sc_sig, _ = _sse_sigs(sess)
        run = sess.hub.run_id
        ckey = (sess.slug, run, start_seq, cur_seq, cur_ver, h_sig, sc_sig, inc_cmd)
        with _sse_cache_lock:
            hit = _sse_batch_cache.get(ckey)
            if hit is not None:
                _sse_batch_cache.move_to_end(ckey)
                return hit
        with _slug_lock(sess.slug):
            h_sig, sc_sig, _ = _sse_sigs(sess)
            ckey = (sess.slug, run, start_seq, cur_seq, cur_ver, h_sig, sc_sig, inc_cmd)
            with _sse_cache_lock:
                hit = _sse_batch_cache.get(ckey)
                if hit is not None:
                    _sse_batch_cache.move_to_end(ckey)
                    return hit
            st_key = (sess.slug, run, h_sig, sc_sig, inc_cmd)
            with _sse_cache_lock:
                st_raw = _sse_state_cache.get(st_key)
                if st_raw is not None:
                    _sse_state_cache.move_to_end(st_key)
            if st_raw is None:
                st_raw = json.dumps(
                    sess.snapshot(slim=True, for_batch=True, include_cmd=inc_cmd),
                    separators=(",", ":"),
                ).encode("utf-8")
                with _sse_cache_lock:
                    _sse_state_cache[st_key] = st_raw
                    _sse_state_cache.move_to_end(st_key)
                    while len(_sse_state_cache) > 32:
                        _sse_state_cache.popitem(last=False)
            evs_raw = json.dumps(evs, separators=(",", ":")).encode("utf-8")
            frame = (
                f"event: batch\nid: {run}:{cur_seq}:{cur_ver}\ndata: ".encode("ascii")
                + b'{"events":' + evs_raw + b',"state":' + st_raw + b"}\n\n"
            )
            with _sse_cache_lock:
                _sse_batch_cache[ckey] = frame
                _sse_batch_cache.move_to_end(ckey)
                while len(_sse_batch_cache) > 32:
                    _sse_batch_cache.popitem(last=False)
            return frame

    def _send_batch_chunks(send_sse, sess, start_seq: int, evs: list, cur_seq: int, cur_ver: int, inc_cmd: bool):
        if len(evs) <= 200:
            send_sse(_get_sse_batch_frame(sess, start_seq, evs, cur_seq, cur_ver, inc_cmd))
            return
        run = sess.hub.run_id
        st_raw = _get_sse_state_bytes(sess, inc_cmd)
        for off in range(0, len(evs), 200):
            chunk = evs[off:off + 200]
            final = off + 200 >= len(evs)           # the state rides once, on the last chunk
            end_seq = cur_seq if final else chunk[-1]["seq"]
            evs_raw = json.dumps(chunk, separators=(",", ":")).encode("utf-8")
            send_sse(
                f"event: batch\nid: {run}:{end_seq}:{cur_ver}\ndata: ".encode("ascii")
                + b'{"events":' + evs_raw + (b',"state":' + st_raw if final else b"") + b"}\n\n"
            )

    def _pack_json_cached(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        etag = f'"{hashlib.sha1(raw).hexdigest()[:16]}"'
        gz = gzip.compress(raw, compresslevel=5) if len(raw) >= 256 else None
        if gz is not None and len(gz) >= len(raw):
            gz = None
        return etag, raw, gz

    def _sock_closed(conn) -> bool:
        try:
            fd = conn.fileno()
            if fd < 0:
                return True
            rdy, _, _ = _select.select([fd], [], [], 0)
            if not rdy:
                return False
            return not conn.recv(1, _socket.MSG_PEEK)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True
        except Exception:
            return False

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60        # waiting for the next request only

        def handle_one_request(self):
            self.connection.settimeout(self.timeout)
            super().handle_one_request()

        def parse_request(self):
            # sendall() counts its timeout over the WHOLE body: a slow phone would get a cut-off file
            ok = super().parse_request()
            self.connection.settimeout(None)
            return ok

        def log_message(self, *a):  # quiet
            pass

        disable_nagle_algorithm = True

        def _accepts_gzip(self) -> bool:
            return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

        def _send(self, code, ctype, body: bytes, extra=None, pre_gz: bytes = None):
            extra_d = dict(extra) if extra else {}
            if (code == 200 and self._accepts_gzip()
                    and (ctype.startswith("text/") or ctype.startswith("application/json"))
                    and "Content-Encoding" not in extra_d
                    and (pre_gz is not None or len(body) >= 1024)):
                gz = pre_gz if pre_gz is not None else gzip.compress(body, compresslevel=5)
                if len(gz) < len(body):
                    body = gz
                    extra_d["Content-Encoding"] = "gzip"
                    extra_d["Vary"] = "Accept-Encoding"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if not any(k.lower() == "cache-control" for k in extra_d):
                self.send_header("Cache-Control", "no-store")
            for k, v in extra_d.items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_cached_json(self, etag: str, raw: bytes, gz: bytes | None):
            hdrs = {"Cache-Control": "no-cache", "ETag": etag}
            if self.headers.get("If-None-Match") == etag:
                self._send(304, "application/json", b"", extra=hdrs)
                return
            self._send(200, "application/json", raw, extra=hdrs, pre_gz=gz)

        def _send_json_gz(self, code, obj):
            body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            extra = None
            if len(body) >= 256 and self._accepts_gzip():
                gz = gzip.compress(body, compresslevel=5)
                if len(gz) < len(body):
                    body = gz
                    extra = {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
            self._send(code, "application/json", body, extra=extra)

        # ── per-request session resolution (?job=<slug>) ──────────────────────
        def _job(self):
            from urllib.parse import urlparse, parse_qs
            return (parse_qs(urlparse(self.path).query).get("job") or [""])[0]

        def _session(self):
            """The session this request is bound to: the ?job=<slug> one (or a lazily-rebuilt
            done view from disk), or the shared idle LANDING for the bare page. None → dead link."""
            slug = self._job()
            if not slug:
                return LANDING
            return session_get(slug)

        def _gate_ok(self):
            """Optional access gate: if LIVE_TOKEN is set (for a public deploy of client
            content), require ?t=<token> once — it's remembered in a cookie thereafter."""
            if not LIVE_TOKEN:
                return True
            from urllib.parse import urlparse, parse_qs
            qt = parse_qs(urlparse(self.path).query).get("t", [""])[0]
            ck = self.headers.get("Cookie", "")
            if qt == LIVE_TOKEN or f"lt={LIVE_TOKEN}" in ck:
                return True
            return False

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._send(200, "text/plain", b"ok")
                return
            if not self._gate_ok():
                self._send(401, "text/html; charset=utf-8",
                           b"<body style='font:16px sans-serif;background:#0f1020;color:#eef0ff;"
                           b"text-align:center;padding:20vh'>\xf0\x9f\x94\x92 Private report."
                           b"<br><small>Append <code>?t=YOUR_TOKEN</code> to the URL.</small></body>")
                return
            # remember the token in a cookie so assets/SSE (no query) pass the gate
            set_cookie = None
            if LIVE_TOKEN:
                from urllib.parse import urlparse, parse_qs
                if parse_qs(urlparse(self.path).query).get("t", [""])[0] == LIVE_TOKEN:
                    set_cookie = {"Set-Cookie": f"lt={LIVE_TOKEN}; Path=/; HttpOnly; SameSite=Lax"}
            # landing (/) and every shareable /s/<slug> serve the SAME page shell; the client reads
            # the slug from location.pathname and binds all its API calls to ?job=<slug>.
            is_share = path.startswith("/s/") and bool(SLUG_RE.match(path[3:]))
            if path.startswith("/static/"):
                key = path[8:]
                ent = static_files.get(key)
                if ent is None:
                    m_old = _STALE_STATIC_RE.match(key)
                    if m_old and m_old.group(1) in static_names:
                        self._send(410, "application/json", b'{"error":"stale_asset","reload":true}',
                                   extra={"Cache-Control": "no-store", "X-Asset-Stale": "1"})
                    else:
                        self._send(404, "text/plain", b"not found")
                    return
                hdrs = {"Cache-Control": "public, max-age=31536000, immutable", "ETag": ent["etag"]}
                if self.headers.get("If-None-Match") == ent["etag"]:
                    self._send(304, ent["ctype"], b"", extra=hdrs)
                    return
                self._send(200, ent["ctype"], ent["raw"], extra=hdrs, pre_gz=ent["gz"])
            elif path in ("/", "/index.html"):
                if LANDING.prefix or not LANDING.auto:
                    self._send(200, "text/html; charset=utf-8", prefix_html, extra=set_cookie, pre_gz=prefix_gz)
                else:
                    self._send(200, "text/html; charset=utf-8", landing_html, extra=set_cookie, pre_gz=landing_gz)
            elif is_share and _slug_known(path[3:]):
                slug = path[3:]
                sess = session_get(slug)
                if sess is not None and not sess.scan.running:
                    if sess.auto and sess.prefix and sess.viewers <= 0:
                        _refresh_session(sess)
                    with sess.hub.cv:
                        h_sig = (sess.hub.run_id, sess.hub.seq, sess.hub._ver, sess.hub._asset_ver,
                                 sess.hub.status, sess.hub.done, sess.hub._rep_id)
                    sc = sess.scan
                    with sc.cv:
                        sc_sig = (sc.seq, sc.handle, sc.running, sc.status, sc.phase, sc.rc, sc.cmd)
                    boot_sig = (h_sig, sc_sig, sess.prefix, _HAVE_CHAT, SCAN_ENABLED, tuple(sorted(DM.items())))
                    with _boot_lock:
                        hit = _boot_cache.get(slug)
                        if hit is not None:
                            _boot_cache.move_to_end(slug)
                    if hit is None or hit[0] != boot_sig:
                        ver_box, assets_box = [], []
                        snap = sess.snapshot(_ver_out=ver_box, _assets_out=assets_box, slim=True)
                        ver = ver_box[0] if ver_box else 0
                        snap["_ver"] = ver
                        assets_full = assets_box[0] if assets_box else {}
                        has_assets = any(assets_full.get(k) for k in ("gallery", "cse", "grids", "linkcards", "gimages"))
                        if has_assets:
                            snap["assets_streamed"] = True
                        else:
                            snap["assets"] = {}
                        init = _safe_inline_json(snap)
                        if has_assets:
                            # Stream lean snapshot before main <script> so counts/layout paint immediately,
                            # then stream heavy assets (incl. base64 gimages) right after in the same response.
                            raw = (boot_pre + init + boot_mid
                                   + boot_assets_pre + _safe_inline_json(assets_full) + boot_assets_post)
                        else:
                            raw = boot_pre + init + boot_mid + boot_tail_plain
                        hit = (boot_sig, raw, gzip.compress(raw, compresslevel=5))
                        with _boot_lock:
                            _boot_cache[slug] = hit
                            _boot_cache.move_to_end(slug)
                            while len(_boot_cache) > 8:
                                _boot_cache.popitem(last=False)
                    self._send(200, "text/html; charset=utf-8", hit[1], extra=set_cookie, pre_gz=hit[2])
                else:
                    self._send(200, "text/html; charset=utf-8", running_html, extra=set_cookie, pre_gz=running_gz)
            elif path.startswith("/s"):
                # forgive a MISREAD /s/<slug> link — the thin second slash reads as l/1/I or drops
                # out, so '.../s/zAbc…' arrives as '.../slzAbc…' or '.../szAbc…'. If it resolves to a
                # real report, 302 to the canonical /s/<slug> (keeping any ?t=token + the cookie).
                rec = _recover_slug(path)
                if rec:
                    q = self.path.split("?", 1)
                    loc = "/s/" + rec + (("?" + q[1]) if len(q) > 1 else "")
                    self._send(302, "text/plain", b"", extra={**(set_cookie or {}), "Location": loc})
                else:
                    # unrecoverable /s… link (garbage or a long-gone report) → send them to the
                    # landing page rather than a dead 404, so a mistyped link still lands somewhere.
                    self._send(302, "text/plain", b"", extra={**(set_cookie or {}), "Location": "/"})
            elif path == "/api/state":
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                slim = (q.get("slim") or [""])[0] == "1"
                sess = self._session()
                if sess is None:
                    self._send(404, "application/json", b'{"error":"unknown job"}')
                    return
                if sess.scan.running or sess.viewers > 0:
                    sess.ensure_producer()
                elif sess.auto:
                    _refresh_session(sess)
                with sess.hub.cv:
                    h_sig = (sess.hub.run_id, sess.hub.seq, sess.hub._ver, sess.hub.status, sess.hub.done, sess.hub._rep_id)
                sc = sess.scan
                with sc.cv:
                    sc_sig = (sc.seq, sc.handle, sc.running, sc.status, sc.phase, sc.rc, sc.cmd)
                ckey = (sess.slug, slim, h_sig, sc_sig)
                with _json_cache_lock:
                    hit = _state_cache.get(ckey)
                    if hit is not None:
                        _state_cache.move_to_end(ckey)
                if hit is None:
                    snap = sess.snapshot(slim=slim)
                    if not slim:
                        snap["elapsed"] = 0 if not sc.running else snap.get("elapsed", 0)
                    hit = _pack_json_cached(snap)
                    with _json_cache_lock:
                        _state_cache[ckey] = hit
                        _state_cache.move_to_end(ckey)
                        while len(_state_cache) > 16:
                            _state_cache.popitem(last=False)
                self._send_cached_json(*hit)
            elif path == "/api/assets":
                sess = self._session()
                if sess is None:
                    etag, raw, gz = _pack_json_cached({})
                    self._send_cached_json(etag, raw, gz)
                    return
                with sess.hub.cv:
                    obj = sess.hub.assets
                    akey = (sess.slug, sess.hub.run_id, sess.hub._asset_ver)
                with _assets_ser_lock:
                    hit = _assets_ser_cache.get(akey)
                    if hit is not None:
                        _assets_ser_cache.move_to_end(akey)
                if hit is None:
                    hit = _pack_json_cached(obj)
                    with _assets_ser_lock:
                        _assets_ser_cache[akey] = hit
                        _assets_ser_cache.move_to_end(akey)
                        while len(_assets_ser_cache) > 8:
                            _assets_ser_cache.popitem(last=False)
                self._send_cached_json(*hit)
            elif path == "/api/stream":
                self._sse()
            elif path == "/asset":
                self._asset()
            elif path == "/media":
                self._media()
            elif path == "/qr":
                self._qr()
            elif path == "/api/links":
                self._links()
            elif path == "/api/domain-links":
                self._domain_links()
            elif path == "/api/replay-media":
                self._replay_media()
            elif path == "/api/scan/stream":
                self._scan_sse()
            elif path == "/api/sessions":
                sig = _sessions_sig()
                with _json_cache_lock:
                    if _sessions_cache[0] == sig and _sessions_cache[1] is not None:
                        etag, raw, gz = _sessions_cache[1], _sessions_cache[2], _sessions_cache[3]
                    else:
                        etag = None
                if etag is None:
                    etag, raw, gz = _pack_json_cached(_sessions_list())
                    with _json_cache_lock:
                        _sessions_cache[:] = [sig, etag, raw, gz]
                self._send_cached_json(etag, raw, gz)
            elif path == "/favicon.ico":
                self._send(204, "text/plain", b"")
            else:
                self._send(404, "text/plain", b"not found")

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not self._gate_ok():
                self._send(401, "application/json", b'{"error":"unauthorized"}')
                return
            if path == "/api/chat":
                self._chat()
            elif path == "/api/scan":
                self._scan_start()
            elif path == "/api/scan/cancel":
                sess = self._session()
                if sess is not None:
                    sess.scan.cancel()
                self._send(200, "application/json", b'{"ok":true}')
            elif path == "/api/sessions/delete":
                try:
                    body = json.loads(self._read_body(4096) or b"{}")
                except Exception:
                    body = {}
                ok, err = _delete_session((body.get("slug") or "").strip())
                self._send(200 if ok else 400, "application/json",
                           json.dumps({"ok": ok, "error": err}).encode("utf-8"))
            elif path == "/api/mail":
                self._mail()
            else:
                self._send(404, "text/plain", b"not found")

        def _mail(self):
            try:
                body = json.loads(self._read_body(4096) or b"{}")
            except Exception:
                body = {}
            to = (body.get("email") or "").strip()
            bucket = (body.get("bucket") or "LIKELY").upper()
            if "@" not in to or "." not in to.split("@")[-1]:
                self._send(400, "application/json", b'{"ok":false,"error":"invalid email"}')
                return
            sess = self._session()
            err = send_links_mail(to, (sess.prefix if sess else "") or "",
                                  bucket if bucket in ("LIKELY", "POSSIBLE") else "")
            self._send(200, "application/json",
                       json.dumps({"ok": not err, "error": err}).encode())

        def _read_body(self, cap=65536):
            try:
                n = min(int(self.headers.get("Content-Length", 0)), cap)
            except ValueError:
                n = 0
            return self.rfile.read(n) if n else b""

        def _links(self):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            bucket = (q.get("bucket") or [""])[0].upper()
            fmt = (q.get("fmt") or ["txt"])[0]
            sess = self._session()
            prefix = (sess.prefix if sess else "") or ""
            is_diff = (q.get("diff") or ["0"])[0] in ("1", "true", "yes")
            links = full_links(prefix, bucket if bucket in ("LIKELY", "POSSIBLE") else "")
            # ?diff=1 appends the deduped + raw crawl lists so the two blocks can be diffed to verify
            # the de-dup (works mid-run: KEPT = the growing crawl's de-duped media, RAW = every URL it
            # has surfaced so far). The two downloads get DISTINCT filenames so they're clearly not the
            # same file: collected_leak_links.txt (just the kept links) vs dedup_proof_kept_vs_raw.txt.
            if is_diff:
                links = links + ["", "# ---- de-dup verification (diff the two blocks below) ----"] \
                    + dedup_diff_lines(prefix)
            body = ("\n".join(links) + "\n").encode("utf-8")
            fname = "dedup_proof_kept_vs_raw.txt" if is_diff else "collected_leak_links.txt"
            extra = {"Content-Disposition": f'attachment; filename="{fname}"'} \
                if fmt == "download" else None
            self._send(200, "text/plain; charset=utf-8", body, extra=extra)

        def _domain_links(self):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            dom = (q.get("d") or [""])[0].strip()
            if not dom:
                self._send(400, "application/json", b'{"error":"domain required"}')
                return
            sess = self._session()
            if sess is None:
                self._send(404, "application/json", b'{"error":"unknown job"}')
                return
            with sess.hub.cv:
                by_dom = sess.hub.report.get("by_domain") or {}
                links = (by_dom.get(dom) or [])[:800]
                ckey = (dom, sess.hub._rep_id)
            with _json_cache_lock:
                hit = _domlinks_cache.get(ckey)
                if hit is not None:
                    _domlinks_cache.move_to_end(ckey)
            if hit is None:
                hit = _pack_json_cached({"domain": dom, "links": links})
                with _json_cache_lock:
                    _domlinks_cache[ckey] = hit
                    _domlinks_cache.move_to_end(ckey)
                    while len(_domlinks_cache) > 64:
                        _domlinks_cache.popitem(last=False)
            self._send_cached_json(*hit)

        def _replay_media(self):
            sess = self._session()
            if sess is None:
                self._send(404, "application/json", b'{"error":"unknown job"}')
                return
            with sess.hub.cv:
                rep = sess.hub.report
                by_dom = rep.get("by_domain") or {}
                domains = rep.get("domains") or []
                ckey = sess.hub._rep_id
            with _json_cache_lock:
                hit = _replay_cache.get(ckey)
                if hit is not None:
                    _replay_cache.move_to_end(ckey)
            if hit is None:
                hit = _pack_json_cached({"images": _replay_media_items(by_dom, domains, limit=2000)})
                with _json_cache_lock:
                    _replay_cache[ckey] = hit
                    _replay_cache.move_to_end(ckey)
                    while len(_replay_cache) > 16:
                        _replay_cache.popitem(last=False)
            self._send_cached_json(*hit)

        def _chat(self):
            if not _HAVE_CHAT:
                self._send(503, "application/json", b'{"error":"chat unavailable"}')
                return
            try:
                body = json.loads(self._read_body(32768) or b"{}")
            except Exception:
                body = {}
            try:
                _wc.sse_start(self)
                kb = _chat.load_kb(KB_FILE)
                ctx = (body.get("scan_context") or "")[:3200]  # roomy: holds counts + a few example URLs per top site
                msgs = _chat.build_messages(kb, ctx, body.get("messages") or [])
                if not any(m.get("role") == "user" for m in msgs):
                    return _wc.sse_fail(self, "Ask me anything about your scan or getting leaks removed.")
                _chat.stream_chat(self, msgs)
            except Exception as e:
                try:
                    _wc.sse_fail(self, f"chat error: {e}")
                except Exception:
                    pass

        def _scan_start(self):
            if not SCAN_ENABLED:
                self._send(503, "application/json", b'{"error":"scan not available on this host"}')
                return
            try:
                body = json.loads(self._read_body(8192) or b"{}")
            except Exception:
                body = {}
            # a pasted profile URL is normalised to the bare username (onlyfans.com/x, instagram.com/x → x)
            handle = clean_handle(body.get("handle"))
            if not handle or len(handle) > 60:
                self._send(400, "application/json", b'{"error":"handle required"}')
                return
            aliases = [a for a in dict.fromkeys(clean_handle(a) for a in (body.get("aliases") or [])
                                                if isinstance(a, str)) if a and a != handle][:12]
            # Every scan is its OWN session (its own slug + shareable /s/<slug> link), so many people
            # can run and watch their own scans at once — the report link is minted immediately.
            slug, err = session_start(handle, aliases,
                                      no_cse=bool(body.get("no_cse")),
                                      no_variations=bool(body.get("no_variations")))
            if err == "busy":
                self._send(429, "application/json",
                           json.dumps({"ok": False, "error": "busy",
                                       "msg": f"All {MAX_LIVE_SCANS} scan slots are in use — try again shortly."}).encode())
                return
            if not slug:
                self._send(500, "application/json",
                           json.dumps({"ok": False, "error": err or "could not start"}).encode())
                return
            self._send(200, "application/json",
                       json.dumps({"ok": True, "slug": slug, "share": "/s/" + slug}).encode())

        def _scan_sse(self):
            sess = self._session()
            if sess is None:
                self._send(404, "application/json", b'{"error":"unknown job"}')
                return
            scan = sess.scan
            use_gz = self._accepts_gzip()
            comp = zlib.compressobj(5, zlib.DEFLATED, 16 + zlib.MAX_WBITS) if use_gz else None

            def send_sse(raw: bytes):
                if comp is not None:
                    self.wfile.write(comp.compress(raw) + comp.flush(zlib.Z_SYNC_FLUSH))
                else:
                    self.wfile.write(raw)
                self.wfile.flush()

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            try:
                run = scan.run_id
                m = re.fullmatch(run + r":([0-9]{1,9})", (self.headers.get("Last-Event-ID") or "").strip())
                if m and int(m[1]) <= scan.seq:
                    # everything newer that is still in the ring, plus a status/command that changed meanwhile
                    new, last, _ = scan.wait_after(int(m[1]), timeout=0)
                    meta = scan.meta_snapshot()
                    last_cmd = meta["cmd"]
                    send_sse(f"id: {run}:{last}\nevent: lines\ndata: ".encode("ascii")
                             + json.dumps({"lines": [e["line"] for e in new], "scan": meta},
                                          separators=(",", ":")).encode("utf-8") + b"\n\n")
                else:
                    snap0 = scan.snapshot()
                    send_sse(f"id: {run}:{snap0['seq']}\nevent: snapshot\ndata: ".encode("ascii")
                             + json.dumps(snap0, separators=(",", ":")).encode("utf-8") + b"\n\n")
                    last = snap0["seq"]
                    last_cmd = snap0["cmd"]
                ping_at = time.monotonic() + 10.0
                while True:
                    if sess._deleted:
                        self.close_connection = True
                        if comp is not None:
                            self.wfile.write(comp.flush(zlib.Z_FINISH))
                            self.wfile.flush()
                        break
                    wait_s = min(0.5, max(0.0, ping_at - time.monotonic()))
                    new, cur, running = scan.wait_after(last, timeout=wait_s)
                    if sess._deleted:
                        self.close_connection = True
                        if comp is not None:
                            self.wfile.write(comp.flush(zlib.Z_FINISH))
                            self.wfile.flush()
                        break
                    if new:
                        if running:
                            time.sleep(0.12)
                            new, cur, running = scan.wait_after(last, timeout=0)
                        cur_cmd = scan.cmd
                        inc_cmd = cur_cmd != last_cmd
                        if inc_cmd:
                            last_cmd = cur_cmd
                        send_sse(f"id: {run}:{cur}\nevent: lines\ndata: ".encode("ascii")
                                 + json.dumps({"lines": [e["line"] for e in new],
                                               "scan": scan.meta_snapshot(include_cmd=inc_cmd)},
                                              separators=(",", ":")).encode("utf-8") + b"\n\n")
                        last = cur
                        ping_at = time.monotonic() + 10.0
                    elif running:
                        if _sock_closed(self.connection):
                            self.close_connection = True
                            break
                        if time.monotonic() >= ping_at:
                            send_sse(b": ping\n\n")
                            ping_at = time.monotonic() + 10.0
                    if not running and last >= cur:
                        cur_cmd = scan.cmd
                        send_sse(f"id: {run}:{cur}\nevent: end\ndata: ".encode("ascii")
                                 + json.dumps(scan.meta_snapshot(include_cmd=(cur_cmd != last_cmd)),
                                              separators=(",", ":")).encode("utf-8") + b"\n\n")
                        if comp is not None:
                            self.wfile.write(comp.flush(zlib.Z_FINISH))
                            self.wfile.flush()
                        break
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                pass
            finally:
                self.close_connection = True

        def _asset(self):
            from urllib.parse import urlparse, parse_qs, unquote
            q = parse_qs(urlparse(self.path).query)
            rel = unquote((q.get("p") or [""])[0])
            try:
                width = max(0, min(1600, int((q.get("w") or ["0"])[0])))
            except ValueError:
                width = 0
            full = os.path.realpath(os.path.join(HERE, rel))
            # jail: must stay inside the repo root, must be a real file
            ext = os.path.splitext(full)[1].lower()
            # images only: the app dir also holds .env (Docker `COPY .`) and the source
            if (not (full == HERE or full.startswith(HERE + os.sep)) or not os.path.isfile(full)
                    or full.startswith(os.path.join(HERE, ".live_sessions") + os.sep)
                    or ext not in CTYPE):
                self._send(404, "text/plain", b"not found")
                return
            accept_webp = bool(width and _HAVE_WEBP and "image/webp" in (self.headers.get("Accept") or "").lower())
            fmt_tag = "w" if accept_webp else "j"
            sig = _file_sig(full)
            etag = f'"{sig[0]:x}-{sig[1]:x}-{sig[2]:x}-{width}-{fmt_tag}"' if sig else None
            base_hdrs = {"Cache-Control": "public, max-age=3600"}
            if width:
                base_hdrs["Vary"] = "Accept"
            if etag:
                base_hdrs["ETag"] = etag
            if etag and self.headers.get("If-None-Match") == etag:
                self._send(304, "image/webp" if accept_webp else CTYPE.get(ext, "application/octet-stream"), b"",
                           extra=base_hdrs)
                return
            try:
                ctype, body = asset_bytes(full, ext, width, accept_webp=accept_webp)
            except OSError:
                self._send(404, "text/plain", b"not found")
                return
            self._send(200, ctype, body, extra=base_hdrs)

        def _qr(self):
            """PNG QR code of a report link, for the downloadable card (scan instead of typing the
            slug). Only encodes THIS server's own /s/<slug> links, so it isn't a generic QR service.
            Uses the `qrcode` lib (Pillow backend); degrades to 404 if it isn't installed."""
            from urllib.parse import urlparse, parse_qs, unquote
            q = parse_qs(urlparse(self.path).query)
            u = unquote((q.get("u") or [""])[0]).strip()
            if not re.match(r"^https?://[A-Za-z0-9.\-:]+(?:/leakscan)?/s/[A-Za-z0-9_-]{6,24}$", u):
                self._send(400, "text/plain", b"bad qr target")
                return
            try:
                box = max(4, min(16, int((q.get("sz") or ["8"])[0])))
            except ValueError:
                box = 8
            try:
                import io
                import qrcode
                qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                                   box_size=box, border=3)   # border ≥3 = the required quiet zone
                qr.add_data(u)
                qr.make(fit=True)
                img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
                buf = io.BytesIO()
                img.save(buf, "PNG")
                self._send(200, "image/png", buf.getvalue(),
                           extra={"Cache-Control": "public, max-age=86400"})
            except Exception:
                self._send(404, "text/plain", b"qr unavailable")

        def _media(self):
            """Proxy + thumbnail a remote media URL for the live wall (deduped crawl images)."""
            from urllib.parse import urlparse, parse_qs, unquote
            q = parse_qs(urlparse(self.path).query)
            url = unquote((q.get("u") or [""])[0])
            try:
                width = max(0, min(1200, int((q.get("w") or ["0"])[0])))
            except ValueError:
                width = 0
            accept_webp = bool(_HAVE_WEBP and "image/webp" in (self.headers.get("Accept") or "").lower())
            ctype, body = fetch_remote_thumb(url, width or 360, accept_webp=accept_webp)
            if not body:
                self._send(404, "text/plain", b"not found")
                return
            etag = f'"{hashlib.sha1(body).hexdigest()[:16]}"'
            hdrs = {"Cache-Control": "public, max-age=3600", "ETag": etag, "Vary": "Accept"}
            if self.headers.get("If-None-Match") == etag:
                self._send(304, ctype, b"", extra=hdrs)
                return
            self._send(200, ctype, body, extra=hdrs)

        def _sse(self):
            slug = self._job()
            if not slug:
                sess = LANDING
                with SESSIONS_LOCK:
                    sess.viewers += 1
                    sess.last_used = time.time()
            else:
                sess = None
                for _ in range(3):
                    cand = session_get(slug)
                    if cand is None:
                        break
                    with SESSIONS_LOCK:
                        if SESSIONS.get(slug) is cand and not cand._deleted:
                            cand.viewers += 1
                            cand.last_used = time.time()
                            sess = cand
                            break
                if sess is None:
                    self._send(404, "application/json", b'{"error":"unknown job"}')
                    return
            hub = sess.hub
            try:
                if sess.scan.running or sess.prefix:
                    sess.ensure_producer()
                elif sess.auto:
                    _refresh_session(sess)
                use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                comp = zlib.compressobj(5, zlib.DEFLATED, 16 + zlib.MAX_WBITS) if use_gz else None

                def send_sse(raw: bytes):
                    if comp is not None:
                        self.wfile.write(comp.compress(raw) + comp.flush(zlib.Z_SYNC_FLUSH))
                    else:
                        self.wfile.write(raw)
                    self.wfile.flush()

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                if use_gz:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                skip_snap = (q.get("skip_snap") or [""])[0] == "1"
                try:
                    after_seq = int((q.get("after") or ["-1"])[0])
                    after_ver = int((q.get("after_ver") or ["-1"])[0])
                except ValueError:
                    after_seq = after_ver = -1
                run = hub.run_id
                leid = (self.headers.get("Last-Event-ID") or "").strip()
                resumed = False
                last_cmd = ""
                if leid:
                    # Check Last-Event-ID before skip_snap so a server restart always resends snapshot
                    m = re.fullmatch(run + r":([0-9]{1,9}):([0-9]{1,9})", leid)
                    if m:
                        req_seq, req_ver = int(m[1]), int(m[2])
                        with hub.cv:
                            cur_seq, cur_ver = hub.seq, hub._ver
                            in_ring = (
                                req_seq <= cur_seq and req_ver <= cur_ver
                                and (req_seq == cur_seq or (hub.recent and hub.recent[0]["seq"] <= req_seq + 1))
                            )
                            missed = [e for e in hub.recent if e["seq"] > req_seq] if in_ring else None
                        if in_ring:
                            last_cmd = sess.scan.cmd
                            _send_batch_chunks(send_sse, sess, req_seq, missed, cur_seq, cur_ver, inc_cmd=True)
                            last, last_ver = cur_seq, cur_ver
                            resumed = True
                elif skip_snap:
                    with hub.cv:
                        cur_seq, cur_ver = hub.seq, hub._ver
                    if cur_seq == after_seq and cur_ver == after_ver:
                        send_sse(b": ok\n\n" + f"event: sync\nid: {run}:{cur_seq}:{cur_ver}\ndata: {{}}\n\n".encode("ascii"))
                        last, last_ver = cur_seq, cur_ver
                        last_cmd = sess.scan.cmd
                        resumed = True
                if not resumed:
                    # 1) hand the late joiner / restarted client the lean snapshot + assets once (cached across joiners)
                    snap_frame, assets_frame, last, last_ver, last_cmd = _get_sse_snap_bundle(sess)
                    send_sse(snap_frame)
                    send_sse(assets_frame)
                # 2) stream deltas; heartbeat keeps proxies from closing an idle connection
                ping_at = time.monotonic() + 10.0
                while True:
                    if hub.closed or sess._deleted:
                        self.close_connection = True
                        if comp is not None:
                            self.wfile.write(comp.flush(zlib.Z_FINISH))
                            self.wfile.flush()
                        break
                    wait_s = min(0.5, max(0.0, ping_at - time.monotonic()))
                    new, cur, cur_ver, done = hub.wait_after_state(last, last_ver, timeout=wait_s)
                    if hub.closed or sess._deleted:
                        self.close_connection = True
                        if comp is not None:
                            self.wfile.write(comp.flush(zlib.Z_FINISH))
                            self.wfile.flush()
                        break
                    if new or cur_ver > last_ver:
                        if not done and new:
                            # coalesce a burst into ONE frame — at 80 leaks/s this cuts SSE
                            # messages ~10x (fewer client reflows) without losing counts
                            time.sleep(0.12)
                            new, cur, cur_ver, done = hub.wait_after_state(last, last_ver, timeout=0)
                        cur_cmd = sess.scan.cmd
                        inc_cmd = cur_cmd != last_cmd
                        if inc_cmd:
                            last_cmd = cur_cmd
                        _send_batch_chunks(send_sse, sess, last, new, cur, cur_ver, inc_cmd=inc_cmd)
                        last, last_ver = cur, cur_ver
                        ping_at = time.monotonic() + 10.0
                    else:
                        if _sock_closed(self.connection):
                            self.close_connection = True
                            break
                        if time.monotonic() >= ping_at:
                            send_sse(b": ping\n\n")
                            ping_at = time.monotonic() + 10.0
                    if done and last >= cur:
                        send_sse(f"event: done\nid: {run}:{cur}:{cur_ver}\ndata: {{}}\n\n".encode("ascii"))
                        if comp is not None:
                            self.wfile.write(comp.flush(zlib.Z_FINISH))
                            self.wfile.flush()
                        break
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                pass
            finally:
                self.close_connection = True
                ev = 0
                with SESSIONS_LOCK:
                    sess.viewers = max(0, sess.viewers - 1)
                    sess.last_used = time.time()
                    if sess.viewers == 0 and not sess.scan.running:
                        sess._wake.set()
                        ev = session_gc()
                if ev:
                    _maybe_trim_allocator()

    return H


PAGE = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Live leak report</title>
<script>if(/^\/s\//.test(location.pathname))document.documentElement.classList.add('is-report');</script>
<style>
:root{--bg:#0f1020;--bg2:#171833;--card:#1c1e3d;--card2:#24264a;--tx:#eef0ff;--mut:#a3a7c9;--acc:#7c5cff;--acc2:#38d9c7;--ok:#38d98a;--warn:#f5b74e;--bad:#ff6b6b;--line:#2c2e57;--r:16px;--b:1px solid var(--line);--m:ui-monospace,Menlo,monospace;--g:linear-gradient(135deg,var(--acc),var(--acc2))}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;color:var(--tx);font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;background:radial-gradient(1200px 600px at 50% -10%,#241b4d 0%,var(--bg) 55%) fixed}
a{color:inherit;text-decoration:none}
b,strong{color:#fff}
code{font:12px var(--m);color:#cbd0f5;background:rgba(124,92,255,.14);padding:1px 5px;border-radius:5px}
.wrap{max-width:1000px;margin:0 auto;padding:0 20px 70px;width:100%}
.topbar{position:relative;z-index:10;display:flex;align-items:center;gap:12px;max-width:1000px;margin:0 auto;padding:16px 20px;flex-wrap:wrap}
.brand{font-weight:800;font-size:19px;display:flex;align-items:center;gap:8px}.brand .lg{color:var(--acc2);font-size:22px}
.live{display:inline-flex;align-items:center;gap:7px;font:700 11px var(--m);letter-spacing:.08em;color:var(--ok);border:1px solid rgba(56,217,138,.3);background:rgba(56,217,138,.08);padding:4px 10px;border-radius:999px}
.live .d{position:relative;width:8px;height:8px;border-radius:50%;background:var(--ok)}
.live.in-view .d::after{content:"";position:absolute;inset:0;border-radius:50%;background:inherit;animation:pulse 1.6s ease-out infinite}
.live.report .d{background:var(--acc2)}
@keyframes pulse{0%{transform:scale(1);opacity:.7}70%{transform:scale(3.2);opacity:0}100%{transform:scale(3.2);opacity:0}}
.controls{margin-left:auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.toggle,.btn{display:inline-flex;align-items:center;gap:9px;cursor:pointer;user-select:none;background:var(--card);border:var(--b);padding:7px 13px;border-radius:999px;font-size:13px;color:var(--tx)}
.toggle:hover,.btn:hover{border-color:var(--acc)}
.toggle .dot{width:34px;height:19px;border-radius:999px;background:#33365e;position:relative;transition:.2s}
.toggle .dot::after{content:"";position:absolute;top:2px;left:2px;width:15px;height:15px;border-radius:50%;background:#fff;transition:.2s}
body.revealed .toggle .dot{background:var(--ok)}body.revealed .toggle .dot::after{left:17px}
.hero{text-align:center;padding:14px 0 6px}
.badge{display:inline-block;font-size:12.5px;color:var(--acc2);background:rgba(56,217,199,.1);border:1px solid rgba(56,217,199,.25);padding:6px 13px;border-radius:999px;margin-bottom:14px}
.hero h1{font-size:clamp(28px,6vw,46px);line-height:1.08;margin:6px 0 12px;letter-spacing:-.5px}
.hl{color:transparent;background:linear-gradient(90deg,var(--acc),var(--acc2));-webkit-background-clip:text;background-clip:text}
.hero .sub{color:var(--mut);font-size:16px;max-width:600px;margin:0 auto 16px}
.sec{margin:26px 0}
.sechead{display:flex;align-items:center;gap:12px;margin:0 0 4px;flex-wrap:wrap}
.sec h2{margin:0;font-size:19px;flex:1}
.lead{color:var(--mut);font-size:13.5px;margin:0 0 14px}
.pill{font-size:11.5px;padding:4px 11px;border-radius:999px;border:var(--b);background:var(--card);color:var(--mut)}
.pill.warn{color:var(--warn);border-color:rgba(245,183,78,.35);background:rgba(245,183,78,.1)}
.pill.acc{color:var(--acc2);border-color:rgba(56,217,199,.3);background:rgba(56,217,199,.09)}
.mut2{color:var(--mut);font-weight:400;font-size:15px}
footer{color:var(--mut);font:11.5px var(--m);text-align:center;padding:10px 20px 30px}
.toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%);background:var(--acc2);color:#0f1020;font-weight:700;padding:11px 18px;border-radius:11px;z-index:40;opacity:0;transition:.3s;pointer-events:none}
.toast.show{opacity:1}
html.is-report #sessionssec,#scanpanel,#livewallsec,#scanconsole,.cardpop,body.phase-idle :is(#stats,#askbar,#chatsec,.ctabar,#barsec,#shotsec,#gsearchsec,#galsosec,#exportsec,#linksec,#topsec,.topbar .controls),body.phase-scanning .ctabar{display:none}
body.phase-idle #scanpanel,:is(body.phase-scanning,body.scandone) :is(#livewallsec,#scanconsole),body.replaying #livewallsec{display:block}
body.scanopen :is(#scanpanel,#scanintro){display:block!important}
body.tab-hidden *,body.tab-hidden *::before,body.tab-hidden *::after{animation:none!important;transition:none!important}
@media(prefers-reduced-motion:reduce){.live .d::after,.sessrow.run .sessdot::after{animation:none!important}.shot.an,.row.flash,.mile.show{animation-duration:.3s!important}}
/*@split:landing*/
.sesslist{display:flex;flex-direction:column;gap:8px}
.sessgrouphd{font:700 12px var(--m);letter-spacing:.6px;text-transform:uppercase;color:var(--mut);margin:6px 2px 1px}
.sessrow{display:flex;align-items:center;gap:12px;padding:11px 13px;border:var(--b);border-radius:11px;background:var(--bg2)}
.sessrow.run{border-color:#2e7d5b;background:linear-gradient(90deg,rgba(38,201,143,.1),transparent 60%)}
.sessrow.queue{border-color:#7a5a1e}
.sessdot{width:9px;height:9px;border-radius:50%;flex:0 0 auto;background:#5b6081}
.sessrow.run .sessdot{position:relative;background:#26c98f}
#sessionssec.in-view .sessrow.run .sessdot::after{content:"";position:absolute;inset:0;border-radius:50%;background:inherit;animation:sesspulse 1.6s ease-out infinite}
.sessrow.queue .sessdot{background:var(--warn)}
@keyframes sesspulse{0%{transform:scale(1);opacity:.65}70%{transform:scale(2.6);opacity:0}100%{transform:scale(2.6);opacity:0}}
.sesshandle{font-weight:700;color:var(--tx)}.sesshandle .at{color:var(--mut)}
.sessmeta{color:var(--mut);font:12px var(--m);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sessrow .grow{flex:1 1 auto;min-width:0;display:flex;flex-direction:column;gap:2px}
.sessbadge{flex:0 0 auto;font:700 11px var(--m);padding:3px 8px;border-radius:999px;letter-spacing:.4px}
.sessbadge.run{color:#26c98f;background:rgba(38,201,143,.14)}
.sessbadge.queue{color:var(--warn);background:rgba(245,183,78,.14)}
.sessbadge.done{color:#9aa0c7;background:rgba(154,160,199,.12)}
.sessopen,.sessdel{flex:0 0 auto;font:700 12px var(--m);border:var(--b);border-radius:9px}
.sessopen{color:var(--acc2);padding:6px 11px}.sessopen:hover{border-color:var(--acc2)}
.sessdel{cursor:pointer;background:transparent;color:#c77;padding:6px 10px}
.sessdel:hover{border-color:#c55;background:rgba(200,80,80,.12);color:#f88}
.sessdel:disabled{opacity:.4;cursor:default}
.scanpanel{background:linear-gradient(135deg,#221a44,var(--card));border:1px solid #3a2f6b;border-radius:var(--r);padding:18px 20px;margin:0 0 22px;box-shadow:0 12px 40px -18px rgba(124,92,255,.5)}
.btn.primary{background:var(--g);color:var(--bg);border:0;font-weight:800}
.btn.primary:hover{filter:brightness(1.08)}
.scanform{display:flex;gap:9px;flex-wrap:wrap;margin:12px 0 0}
.scanform input{flex:1;min-width:170px;background:var(--bg2);border:var(--b);color:var(--tx);border-radius:11px;padding:11px 14px;font-size:14px;outline:none}
.scanform input:focus{border-color:var(--acc)}
.btn.opt{background:var(--bg2);color:var(--mut);font-weight:700;white-space:nowrap}
.btn.opt:before{content:'○';font-size:14px;line-height:1}
.btn.opt[aria-pressed=true]{background:rgba(255,107,107,.15);border-color:var(--bad);color:#ffc0c0}
.btn.opt[aria-pressed=true]:before{content:'✕'}
/*@end:landing*/
/*@split:scan*/
.live.scanning{color:var(--warn);border-color:rgba(245,183,78,.4);background:rgba(245,183,78,.1)}
.live.scanning .d{background:var(--warn)}
.progwrap{position:sticky;top:0;z-index:40;max-width:1000px;margin:0 auto;padding:0 20px 8px;display:flex;align-items:center;gap:10px}
.progwrap[hidden]{display:none}
.progwrap .progsteps{flex:1;display:flex;gap:4px;height:6px;align-items:stretch}
.progwrap .seg{position:relative;flex:1;border-radius:999px;background:rgba(124,92,255,.14);overflow:hidden}
#progwrap.in-view .seg{transition:background .3s}
.progwrap .seg.done{background:linear-gradient(90deg,var(--acc),var(--acc2));box-shadow:0 0 10px -3px var(--acc)}
.progwrap .seg.active{background:rgba(245,183,78,.16)}
.progwrap .seg .fill{position:absolute;left:0;top:0;bottom:0;width:0;border-radius:999px;background:linear-gradient(90deg,var(--warn),#ffd27a);box-shadow:0 0 10px -2px var(--warn)}
#progwrap.in-view .seg .fill{transition:width .5s ease}
.progwrap .seg.active.indet .fill{width:45%}
#progwrap.in-view .seg.active.indet .fill{animation:segslide 1.25s ease-in-out infinite}
@keyframes segslide{0%{transform:translateX(-100%)}100%{transform:translateX(230%)}}
.progwrap .progtx{flex:0 0 auto;font:600 11px var(--m);color:var(--mut);white-space:nowrap}
.feed{max-height:180px;overflow:auto;border:var(--b);border-radius:11px;background:#0a0b16;margin:0 0 12px}
.row{display:flex;align-items:center;gap:10px;padding:8px 15px;border-bottom:1px solid #23264d;font:12px var(--m)}
#feed.in-view .row.flash{animation:rowin .9s ease-out}
@keyframes rowin{0%{background:rgba(124,92,255,.22);transform:translateX(12px)}100%{background:transparent;transform:none}}
.row .ic{width:16px;flex:0 0 16px;text-align:center}
.row .d{color:#fff;font-weight:700;flex:0 0 auto;max-width:34%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row .u{color:var(--mut);flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row .b{font-size:9px;font-weight:700;padding:2px 6px;border-radius:5px;flex:0 0 auto}
.b.LIKELY{color:var(--ok);border:1px solid rgba(56,217,138,.35)}.b.POSSIBLE{color:var(--warn);border:1px solid rgba(245,183,78,.35)}
.scanlog{display:flex;flex-direction:column-reverse;background:#0a0b16;border:var(--b);border-radius:11px;padding:13px 14px;font:12px var(--m);color:#9fb0d8;max-height:min(56vh,440px);overflow:auto;white-space:pre-wrap;margin:0}
.console{margin:26px 0}
.consolehead{display:flex;align-items:center;gap:10px;margin:0 0 11px;flex-wrap:wrap}
.consolehead .chead{font-weight:800;font-size:17px}
.consolehead .pill,.cmdhead .pill{margin-left:auto}
.cmdbox{margin:0 0 14px}
.cmdhead{display:flex;align-items:center;gap:10px;margin:0 0 7px;flex-wrap:wrap}
.cmdhead .ct{font-weight:700;font-size:13.5px}
.cmdpre{background:#0a0b16;border:var(--b);border-radius:11px;padding:12px 14px;margin:0;font:11.5px var(--m);color:#9fe8d8;white-space:pre-wrap;word-break:break-all;max-height:160px;overflow:auto}
.mile{position:fixed;left:50%;top:14%;transform:translateX(-50%) scale(.7);z-index:30;font:800 28px var(--m);color:var(--bg);letter-spacing:.5px;padding:14px 26px;border-radius:14px;background:linear-gradient(135deg,var(--acc2),var(--acc));box-shadow:0 20px 60px -12px rgba(124,92,255,.6);opacity:0;pointer-events:none}
.mile.show{animation:mile 2.4s cubic-bezier(.2,1.2,.3,1)}
@keyframes mile{0%{opacity:0;transform:translateX(-50%) scale(.7)}12%{opacity:1;transform:translateX(-50%) scale(1)}80%{opacity:1}100%{opacity:0;transform:translateX(-50%) scale(1.05)}}
.wallempty{grid-column:1/-1;color:var(--mut);font:13px var(--m);padding:14px 2px;text-align:center}
/*@end:scan*/
/*@split:report*/
.herofaces{display:flex;justify-content:center;align-items:center;margin:0 auto 16px;min-height:0}
.herofaces:empty{display:none}
.herofaces .hf,.herofaces .hfmore{width:52px;height:52px;border-radius:50%;margin-left:-14px;border:2px solid var(--bg);box-shadow:0 3px 10px rgba(0,0,0,.4);background:var(--card2);flex:0 0 auto}
.herofaces .hf{overflow:hidden;transition:transform .25s,margin .25s}
.herofaces .hf:first-child{margin-left:0}
.herofaces .hf:hover{transform:translateY(-4px) scale(1.1);z-index:3}
.herofaces .hf img{width:100%;height:100%;object-fit:cover;object-position:top center;display:block;filter:blur(9px) brightness(.72);transition:filter .35s}
body.revealed .herofaces .hf img{filter:none}
.herofaces .hfmore{color:var(--mut);display:flex;align-items:center;justify-content:center;font:700 14px -apple-system,system-ui,sans-serif}
.chips{display:flex;flex-wrap:wrap;gap:7px;justify-content:center;margin:0 auto 6px;max-width:680px;min-height:28px}
#gsearchsec,#galsosec,#linksec,#exportsec{content-visibility:auto;contain-intrinsic-size:auto 500px}
.chip2{background:var(--card);border:var(--b);color:#c7cbf0;padding:4px 11px;border-radius:999px;font-size:12.5px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(158px,1fr));gap:13px;margin:22px 0}
.stat{background:var(--card);border:var(--b);border-radius:14px;padding:15px 17px}
.stat .k{color:var(--mut);font-size:11.5px;text-transform:uppercase;letter-spacing:.06em}
.stat .v{font-size:30px;font-weight:750;margin-top:5px;line-height:1;font-variant-numeric:tabular-nums}
.stat .s{color:var(--mut);font-size:12px;margin-top:6px}
.stat.q,.cardbtn,.ctabar{background:linear-gradient(135deg,#241b4d,var(--card));border:1px solid #3a2f6b}.stat.q .v{color:var(--acc2)}
#stats.in-view .stat.pulse{animation:spulse .6s ease}
@keyframes spulse{0%{border-color:var(--acc)}100%{border-color:var(--line)}}
.band{display:flex;align-items:center;gap:9px;margin-top:10px}
.band .t{flex:1;height:7px;border-radius:999px;background:#2a2c55;position:relative;overflow:hidden}
.band .t i{position:absolute;inset:0 auto 0 0;width:0;background:linear-gradient(90deg,var(--ok),var(--acc2),var(--acc))}
#stats.in-view .band .t i{transition:width .8s ease}
.band small{color:var(--mut);font-size:11px;white-space:nowrap}
.bars{display:flex;flex-direction:column;gap:8px;background:var(--card);border:var(--b);border-radius:var(--r);padding:16px 18px}
.bar{display:grid;grid-template-columns:170px 1fr 84px;align-items:center;gap:12px;font-size:13px}
.bar .bl{color:#dfe3ff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}
.bar .bt{background:#22254a;border-radius:999px;height:12px;overflow:hidden}
.bar .bt i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--acc),var(--acc2));border-radius:999px}
#bars.in-view .bar .bt i{transition:width .9s cubic-bezier(.2,.7,.2,1)}
.bar .bv{text-align:right;color:var(--mut);font-variant-numeric:tabular-nums;font-size:12.5px}
.bar .bv b{color:#fff}
@media(max-width:560px){.bar{grid-template-columns:110px 1fr 64px}}
.shots{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px}
.shot,.wtile{position:relative;border:var(--b);border-radius:12px;overflow:hidden;background:#0e131c;cursor:pointer}
.shot{aspect-ratio:4/3}
#shotgrid.in-view .shot.an{animation:rise .6s cubic-bezier(.16,1,.3,1)}
.shot img,.wtile img{width:100%;height:100%;object-fit:cover;display:block;transition:filter .35s}
.shot img{filter:blur(17px) brightness(.72)}
.wtile img{filter:blur(15px) brightness(.72)}
body.revealed :is(.shot img,.wtile img,.gsthumb img),.shot.show img,.wtile.show img,.gspanel.revealed .gsthumb img{filter:none}
.shot .scan{position:absolute;left:0;right:0;top:0;height:26%;opacity:0;pointer-events:none;background:linear-gradient(180deg,rgba(56,217,199,.5),transparent);box-shadow:0 0 22px 4px rgba(56,217,199,.3)}
#shotgrid.in-view .shot.an .scan{animation:sweep .6s ease-out}
.shot .cap,.wtile .cap{position:absolute;left:0;right:0;bottom:0;display:flex;justify-content:space-between;align-items:center}
.shot .cap{padding:16px 10px 7px;font-size:12.5px;font-weight:600;background:linear-gradient(transparent,rgba(0,0,0,.9));gap:8px}
.shot .cap .c{color:var(--acc2);font-variant-numeric:tabular-nums}
.shot .stamp,.wtile .stamp{position:absolute;font-family:var(--m);font-weight:800;letter-spacing:.5px;color:#fff;background:var(--bad);border-radius:6px;transform:rotate(-7deg);box-shadow:0 4px 14px -4px rgba(255,107,107,.7)}
.shot .stamp{top:9px;left:9px;font-size:11px;padding:3px 7px}
#shotgrid.in-view .shot.an .stamp{animation:thunk .5s cubic-bezier(.2,1.4,.3,1)}
.shot .rv,.wtile .rv,.gsthumb .lock{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none}
.shot .rv{font-size:12px;color:#e9eefc;text-shadow:0 1px 5px #000}
body.revealed :is(.shot .rv,.wtile .rv,.gsthumb .lock),.shot.show .rv,.wtile.show .rv,.gspanel.revealed .gsthumb .lock{display:none}
@keyframes rise{from{opacity:0;transform:translateY(16px) scale(.94)}to{opacity:1;transform:none}}
@keyframes sweep{0%{transform:translateY(-120%);opacity:0}12%{opacity:1}100%{transform:translateY(460%);opacity:0}}
@keyframes thunk{0%{transform:rotate(-7deg) scale(2.6);opacity:0}60%{opacity:1}100%{transform:rotate(-7deg) scale(1);opacity:1}}
.dragrow{display:flex;align-items:flex-start;gap:14px;overflow-x:auto;padding:2px 2px 14px;cursor:grab;scroll-snap-type:x proximity}
.dragrow.drag{cursor:grabbing;scroll-snap-type:none}
.dragrow::-webkit-scrollbar{height:9px}.dragrow::-webkit-scrollbar-thumb,.lg ul::-webkit-scrollbar-thumb{background:#33365e;border-radius:999px}
.gstrip{padding-bottom:16px}
.gspanel{position:relative;flex:0 0 auto;width:min(86vw,390px);scroll-snap-align:start;border:1px solid #000;border-radius:14px;overflow:hidden;background:#1b1b1d;height:940px}
.gspanel::after{content:'';position:absolute;left:0;right:0;bottom:0;height:70px;background:linear-gradient(180deg,transparent,#1b1b1d);pointer-events:none;z-index:6}
.gp{position:relative;padding-bottom:14px}
.gs{display:flex;justify-content:space-between;align-items:center;padding:10px 17px 2px;color:#fff}
.gc{font:600 15px -apple-system,'Segoe UI',Roboto,sans-serif;display:flex;align-items:center;gap:6px}.gc i{font-style:normal;font-size:12px}
.gy{display:flex;align-items:center;gap:6px}.gy svg,.gr svg{display:block}
.gb{position:relative;display:flex;justify-content:center;align-items:center;padding:10px 0 12px}
.gslogo b{font-weight:800;font-size:27px;line-height:1}
.gslogo b:nth-child(1),.gslogo b:nth-child(4){color:#4285F4}.gslogo b:nth-child(2),.gslogo b:nth-child(6){color:#EA4335}.gslogo b:nth-child(3){color:#FBBC05}.gslogo b:nth-child(5){color:#34A853}
.gr{position:absolute;right:15px;display:flex;align-items:center;gap:13px}
.gd{position:absolute;left:12px;top:-1px;width:7px;height:7px;border-radius:50%;background:#ea4335}
.ga{width:27px;height:27px;border-radius:50%;flex:0 0 auto;background:conic-gradient(from 20deg,#f28b82,#fdd663,#81c995,#78d9ec,#c58af9,#f28b82)}
.gq{display:flex;align-items:center;gap:11px;margin:0 15px;background:#303134;border-radius:999px;padding:12px 17px}
.gq span{flex:1;color:#e8eaed;font-size:15.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gq svg,.gl svg,.wi2 svg{flex:0 0 auto}
.g2{display:flex;gap:19px;padding:13px 16px 0;color:#9aa0ac;font-size:14.5px;overflow:hidden;white-space:nowrap}
.g2 .on{color:#fff;font-weight:600;border-bottom:3px solid #8ab4f8;padding-bottom:9px}
.gf{display:flex;align-items:center;gap:9px;padding:13px 15px;border-bottom:1px solid #2b2b2d;overflow:hidden;white-space:nowrap}
.gf b{color:#e8eaed;font-size:14px}
.sp{color:#c7c7c9;font-size:14px;border:1px solid #48494b;border-radius:999px;padding:6px 15px}
.sp.on{color:#a8c7fa;border-color:transparent;background:#1e3a5f;font-weight:600}
.sk{margin-left:auto;color:#c7c7c9;font-size:18px;letter-spacing:-1px}
.gsm{column-count:2;column-gap:6px;padding:9px 8px 0}
.gscell{break-inside:avoid;margin-bottom:13px}
.gsthumb{position:relative;aspect-ratio:3/4;border-radius:13px;overflow:hidden;background:#111}
.gsthumb img{width:100%;height:100%;display:block;object-fit:cover;object-position:top center;filter:blur(12px) brightness(.78);transition:filter .3s}
.gsthumb .lock{font-size:19px}
.gm{position:absolute;left:7px;bottom:7px;background:rgba(0,0,0,.6);color:#fff;font:500 11px -apple-system,sans-serif;padding:2px 8px;border-radius:8px;pointer-events:none;z-index:2}
.gx{font-size:14px;color:#e8eaed;margin:7px 4px 1px;line-height:1.3;display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical;overflow:hidden}
.gu{font-size:12.5px;color:#9aa0ac;margin:0 4px;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.gu.mut{color:#70757f}
a.gscell{display:block;cursor:pointer}a.gscell:hover .gx{color:var(--acc2)}
a.gwrow{cursor:pointer}a.gwrow:hover{background:rgba(255,255,255,.03)}a.gwrow:hover .wi{text-decoration:underline}
.gl{position:absolute;left:50%;bottom:15px;transform:translateX(-50%);z-index:8;display:flex;align-items:center;justify-content:center;gap:9px;width:max-content;max-width:82%;background:#303134;color:#e8eaed;border-radius:999px;padding:10px 20px;font-size:14.5px;box-shadow:0 8px 22px -8px #000}
.wl{padding:2px 0 0}
.gwrow{padding:16px 16px 17px;border-bottom:1px solid #2b2b2d;display:block}
.wt{display:flex;align-items:center;gap:11px}
.wf{width:30px;height:30px;border-radius:50%;flex:0 0 auto;display:flex;align-items:center;justify-content:center;font:700 13px -apple-system,sans-serif;color:#15151a}
.ws{flex:1;min-width:0;display:flex;flex-direction:column;line-height:1.25}
.wn{color:#e8eaed;font-size:14px}.wu{color:#9aa0ac;font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wk{color:#c7c7c9;font-size:18px;flex:0 0 auto;letter-spacing:-1px}
.wi{display:block;color:#a3c9ff;font-size:20px;line-height:1.25;margin:13px 0 9px;font-weight:400}
.wp{color:#bdc1c6;font-size:14px;line-height:1.42;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}
.gn{position:absolute;left:0;right:0;bottom:13px;display:flex;align-items:center;justify-content:center;gap:10px;padding:0 13px;z-index:8}
.wb{width:46px;height:46px;border-radius:50%;background:rgba(42,43,47,.94);color:#e8eaed;display:flex;align-items:center;justify-content:center;font-size:23px;flex:0 0 auto}
.wi2{flex:1;max-width:290px;display:flex;align-items:center;gap:11px;background:rgba(42,43,47,.94);border-radius:999px;padding:12px 19px;color:#e8eaed;font-size:15px}
.wi2 span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lg a:hover,.toplist a:hover .tu,.shot .cap a.hostln:hover{color:var(--acc2)}
.toplist{list-style:none;margin:0}
.lg{border:var(--b);border-radius:10px;background:var(--bg2);overflow:hidden}
.lg summary{cursor:pointer;padding:9px 13px;font-weight:600;font-size:13px;display:flex;justify-content:space-between;gap:8px;list-style:none}
.lg summary::-webkit-details-marker{display:none}
.lg summary .mut{color:var(--mut);font:600 12px var(--m)}
.ctabar{display:flex;flex-wrap:wrap;align-items:center;gap:14px;border-radius:var(--r);padding:16px 20px;margin:22px 0}
.ctabar .ct{flex:1;min-width:200px}.ctabar .ct b{font-size:16px}.ctabar .ct span{display:block;color:var(--mut);font-size:13px;margin-top:2px}
.linkactions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:0 0 12px}
.mailin{background:var(--bg2);border:var(--b);color:var(--tx);border-radius:11px;padding:8px 13px;font-size:13px;outline:none;min-width:190px}
.mailin:focus,.exportbox:focus{border-color:var(--acc)}
.lgfull{display:grid;grid-template-columns:1fr 1fr;gap:6px;align-items:start}
@media(max-width:760px){.lgfull{grid-template-columns:1fr}}
.livewall{display:grid;grid-template-columns:repeat(auto-fill,minmax(132px,1fr));gap:9px;min-height:60px}
.wtile{aspect-ratio:3/4}
#livewall.in-view .wtile.an{animation:rise .5s cubic-bezier(.16,1,.3,1)}
.wtile a.wlink{display:block;width:100%;height:100%}
.wtile .cap{padding:15px 8px 6px;font:600 10.5px var(--m);background:linear-gradient(transparent,rgba(0,0,0,.92));gap:6px}
.wtile .cap span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wtile .cap a.hostln,.shot .cap a.hostln{color:inherit;position:relative;z-index:2;pointer-events:auto}
.wtile .cap a.hostln:hover{color:var(--acc);text-decoration:underline}
.shot .cap a.hostln:hover{text-decoration:underline}
.wtile .cap .c{color:var(--acc2);flex:0 0 auto}
.wtile .stamp{top:7px;left:7px;font-size:10px;padding:2px 6px}
.wtile .rv{font-size:15px}
.toplist{padding:14px 16px;display:flex;flex-direction:column;gap:7px;background:var(--card);border:var(--b);border-radius:var(--r);counter-reset:tr}
.toplist li{display:flex;align-items:center;gap:11px;font:12.5px var(--m);min-width:0}
.toplist li::before{counter-increment:tr;content:counter(tr);color:var(--acc2);font-weight:700;width:20px;flex:0 0 20px;text-align:right}
.toplist .td{color:#fff;font-weight:700;flex:0 0 auto;max-width:32%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.toplist .tu{color:var(--mut);flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.toplist .tk{flex:0 0 auto;font-size:11px}
.btn.share{background:var(--g);color:var(--bg);border:0;font-weight:800}.btn.share:hover{filter:brightness(1.08)}
.exportbox{width:100%;height:320px;margin-top:10px;background:#0a0b16;border:var(--b);border-radius:11px;padding:12px 14px;color:#aeb4e0;font:11.5px var(--m);resize:vertical;outline:none}
/*@end:report*/
/*@split:actions*/
.lg ul{margin:0;padding:6px 10px 10px 26px;display:flex;flex-direction:column;gap:5px;max-height:300px;overflow-y:auto;overscroll-behavior:contain}
.lg ul::-webkit-scrollbar{width:8px}
.lg li{font:11px/1.7 var(--m);min-height:1.7em;color:#aeb4e0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:0 0 auto}
.lg li a{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mailmsg{color:var(--mut);font-size:12.5px}
.dmrow{display:flex;gap:9px;flex-wrap:wrap}
.dm{padding:9px 15px;border-radius:11px;font-weight:700;font-size:13px;color:#fff;display:inline-flex;gap:7px;align-items:center;cursor:pointer}
.dm.ig{background:linear-gradient(135deg,#f58529,#dd2a7b,#8134af)}.dm.wa{background:#25d366;color:#043}.dm.tg{background:#2aabee}
.megalist{list-style:none;margin:0;padding:4px 16px;background:var(--card);border:var(--b);border-radius:var(--r);max-height:440px;overflow:auto}
.megalist li{display:flex;justify-content:space-between;align-items:baseline;gap:4px 14px;flex-wrap:wrap;padding:10px 0}
.megalist li+li{border-top:var(--b)}
.megalist a{color:#fff;font-weight:700;overflow-wrap:anywhere}.megalist span{color:var(--mut);font-size:13px}
.gtwo{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:720px){.gtwo{grid-template-columns:1fr}}
.gcol{background:var(--card);border:var(--b);border-radius:14px;padding:15px 17px}
.gcol h3{margin:0 0 11px;font-size:15px}
.glist.gscroll{max-height:360px;overflow:auto}
.grow{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:8px 0;border-bottom:var(--b)}
.gdom{color:#c7cbf0;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.gdom:hover{color:var(--acc2)}
.gurls{flex:0 0 auto;font:700 11px var(--m);color:var(--warn);background:rgba(245,183,78,.1);border:1px solid rgba(245,183,78,.3);border-radius:999px;padding:2px 9px}
.gtop{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:9px}
.gtop li{font-size:12px}.gtop a{color:#8ab4f8;word-break:break-all}.gtop a:hover{text-decoration:underline}
/*@end:actions*/
/*@split:card*/
.cardpop{position:fixed;inset:0;z-index:60;display:none;align-items:center;justify-content:center;padding:20px;background:rgba(6,7,18,.86);backdrop-filter:blur(6px)}
.cardpop.show{display:flex}
.cardbox{display:flex;flex-direction:column;gap:12px;max-width:min(430px,94vw);max-height:94vh;padding:16px;background:var(--card);border:var(--b);border-radius:18px;box-shadow:0 30px 90px rgba(0,0,0,.65)}
.cardbox img{width:100%;max-height:72vh;object-fit:contain;border-radius:12px;background:var(--bg)}
.cardrow{display:flex;align-items:center;justify-content:space-between;gap:12px}.cardrow .mut{font-size:12.5px}.cardrow .btn{flex:0 0 auto;white-space:nowrap}
/*@end:card*/
/*@split:chat*/
.askbar{max-width:none;margin:0 0 22px}
.askans{display:flex;flex-direction:column;gap:8px;max-height:0;overflow:hidden;transition:max-height .3s ease}
.askans.on{max-height:280px;overflow:auto;margin-bottom:10px;padding:2px}
.askpill{display:flex;align-items:center;gap:8px;background:var(--card);border:var(--b);border-radius:999px;padding:5px 5px 5px 17px}
.askpill:focus-within,.cform input:focus{border-color:var(--acc)}
.askpill input{flex:1;background:transparent;border:0;color:var(--tx);font-size:14px;outline:none;padding:9px 0}
.askgo{flex:0 0 auto;width:40px;height:40px;border-radius:999px;border:0;cursor:pointer;color:var(--bg);font-size:17px;background:var(--g)}
.askans .msg{max-width:100%;font-size:13px;padding:8px 12px}
.chat{background:var(--card);border:var(--b);border-radius:var(--r);padding:13px 14px}
.clog{display:flex;flex-direction:column;gap:8px;max-height:200px;overflow:auto;padding:2px}
#chatsec{max-width:720px}#chatsec .lead{display:none}#chatsec .msg{font-size:13px;padding:7px 11px}
.msg{max-width:84%;padding:9px 13px;border-radius:13px;font-size:14px;line-height:1.5;white-space:pre-wrap;word-break:break-word}
.msg.bot{background:var(--card2);border:var(--b);align-self:flex-start;border-bottom-left-radius:4px}
.msg.me{background:var(--acc);color:var(--bg);align-self:flex-end;border-bottom-right-radius:4px;font-weight:500}
.qr{display:flex;flex-wrap:wrap;gap:7px;margin:10px 0 4px}
.qr b{cursor:pointer;font:500 12.5px sans-serif;color:var(--acc2);background:rgba(56,217,199,.08);border:1px solid rgba(56,217,199,.28);padding:5px 11px;border-radius:999px}
.cform{display:flex;gap:8px;margin-top:10px}
.cform input{flex:1;background:var(--bg2);border:var(--b);color:var(--tx);border-radius:11px;padding:11px 14px;font-size:14px;outline:none}
.cform button{background:var(--g);border:0;color:var(--bg);font-weight:700;border-radius:11px;padding:0 16px;cursor:pointer;font-size:16px}
/*@end:chat*/
</style></head><body>
<div class=topbar>
  <a class=brand href="/" title="Back to the start page"><span class=lg>🛡</span> Live leak <b>report</b></a>
  <span class="live report" id=live><span class=d></span> <span id=livetx>LIVE</span></span>
  <div class=controls>
    <button class="btn share" id=sharebtn hidden>🔗 Copy report link</button>
    <label class=toggle><input type=checkbox id=reveal hidden><span class=dot></span> Reveal</label>
  </div>
</div>
<div class=progwrap id=progwrap hidden><div class=progsteps id=progsteps></div><span class=progtx id=progtx></span></div>
<div class=wrap>
  <div class=hero>
    <div class=badge id=statusbadge>● auto-updating from the live scan</div>
    <h1><span class=hl id=h_leaks>0</span> leaked files across <span class=hl id=h_sites>0</span> sites</h1>
    <div class=herofaces id=herofaces></div>
    <div class=sub id=subline>Real-time map of everywhere this creator's content has been reposted — screenshots, Google hits, and every detected link.</div>
    <div class=chips id=chips></div>
  </div>

  <div class=stats id=stats>
    <div class=stat><div class=k>Leaked files</div><div class="v" id=s_total>0</div>
      <div class=band><div class=t><i id=band_total></i></div><small id=band_totaltx>—</small></div></div>
    <div class="stat q"><div class=k>DMCA-ready</div><div class="v" id=s_likely>0</div><div class=s>high-confidence · ready to file</div></div>
    <div class=stat><div class=k>Sites hosting</div><div class="v" id=s_sites>0</div><div class=s id=s_sites_s>domains</div></div>
    <div class=stat><div class=k>Direct media URLs</div><div class="v" id=s_dm>0</div><div class=s>images &amp; videos</div></div>
    <div class="stat q"><div class=k>Takedown quote</div><div class="v" id=s_quote>€0</div>
      <div class=band><small>€250</small><div class=t><i id=band_price></i></div><small>€500</small></div>
      <div class=s id=s_monthly>one-time · optional ongoing protection</div></div>
  </div>

  <div class=askbar id=askbar hidden>
    <div class=askans id=askans></div>
    <form class=askpill id=askform autocomplete=off>
      <input id=askinput type=text maxlength=1000 placeholder="Ask anything — leaks, DMCA, or how this works…" autocomplete=off>
      <button class=askgo id=asksend type=submit aria-label=Ask>➤</button>
    </form>
  </div>

  <div class=ctabar>
    <div class=ct><b>Need these taken down?</b><span>Copy every link, or reach out and we'll handle the removals.</span></div>
    <div class=dmrow id=dmrow></div>
    <button class=btn id=newscanbtn hidden>⚡ New deep scan</button>
  </div>

  <div class=sec id=livewallsec>
    <div class=sechead><h2>Leaks coming in <span class=mut2 id=wallsub>— live</span></h2><span class=pill acc id=wallcount>0 shown</span></div>
    <p class=lead>Every image the crawler is pulling right now, de-duplicated as it lands. Blurred — flip <b>Reveal</b> to view.</p>
    <div class=livewall id=livewall></div>
  </div>

  <div class=scanpanel id=scanpanel>
    <div id=scanintro>
      <div class=sechead><h2>Start a deep scan</h2><span class=pill id=scanpill>idle</span></div>
      <p class=lead>Enter a handle and hit Start — the full pipeline runs (presence → deep crawl of every known leak site → clean → triage → Google CSE → gallery → DMCA export). The images and counts fill in live as it goes.</p>
      <div class=scanform>
        <input id=scanhandle placeholder="handle to scan — e.g. janedoee" autocomplete=off>
        <input id=scanaliases placeholder="other names / aliases, comma-separated (optional)" autocomplete=off>
        <button type=button class="btn opt" id=optnocse aria-pressed=false
          title="Skip the Google Programmable Search pass — no 'Also all over Google' evidence grid. Faster; crawl-only.">No CSE</button>
        <button type=button class="btn opt" id=optnovar aria-pressed=false
          title="Scan only the handle + aliases you type — skip the title-harvest that discovers extra re-upload handles.">No variations</button>
        <button class="btn primary" id=scango>🔍 Start deep scan</button>
      </div>
    </div>
  </div>

  <div class=sec id=sessionssec>
    <div class=sechead><h2>Live scans on this server</h2><span class=pill id=sesspill>—</span></div>
    <p class=lead>Everyone's scans in one place — what's <b>running</b> now, what's <b>queued</b> behind it, and finished <b>history</b>. Open any one, or delete it to free the queue / disk.</p>
    <div class=sesslist id=sesslist><div class=mut2>loading…</div></div>
  </div>

  <div class=sec id=barsec>
    <div class=sechead><h2>Where the leaks are</h2><span class=pill acc id=dompill>top domains</span></div>
    <p class=lead>Every site found hosting this content, ranked by how many files it's carrying. <span class=mut2>Bar length is log-scaled so smaller sites stay visible next to the biggest — the number is the true count.</span></p>
    <div class=bars id=bars></div>
  </div>

  <div class=sec id=topsec>
    <div class=sechead><h2>Top results</h2><span class=pill acc id=toppill>most-linked</span></div>
    <p class=lead>The highest-volume public posts — a representative link from each top site, ready to open.</p>
    <ol class=toplist id=toplist></ol>
  </div>

  <div class=sec id=megasec hidden>
    <div class=sechead><h2>Mega folders</h2><span class=pill acc id=megapill></span></div>
    <p class=lead>Full content packs shared as Mega folders under this name, newest first. Each link opens the pack's page.</p>
    <ul class=megalist id=megalist></ul>
  </div>

  <div class=sec id=shotsec>
    <div class=sechead><h2>Site screenshots</h2><span class=pill id=shotpill>0 captured</span></div>
    <p class=lead>Live page captures of the sites hosting the content. Blurred — flip <b>Reveal</b> to view.</p>
    <div class="dragrow gstrip" id=siteshotgrids hidden></div>
    <div class=shots id=shotgrid></div>
  </div>

  <div class=sec id=gsearchsec hidden>
    <div class=sechead><h2>Google search results</h2>
      <span class=pill warn>🔗 leak result links · drag to scroll</span></div>
    <p class=lead id=gslead>Reconstructed from Google's live index (Custom Search) — every public page where this creator surfaces, as search-result links. Drag sideways to browse them all.</p>
    <div class="dragrow gstrip" id=gstrip></div>
  </div>

  <div class=sec id=galsosec hidden>
    <div class=sechead><h2>Also all over Google</h2><span class=pill warn>🔞 blurred · tap any image</span></div>
    <p class=lead id=galead>Google is indexing your name across public sites — the pages anyone finds just by searching. We get them delisted from Google too.</p>
    <div class=gtwo>
      <div class=gcol><h3>Sites indexing you on Google</h3><div class="glist gscroll" id=gsites></div></div>
      <div class=gcol><h3>Top public results</h3><ol class=gtop id=gtop></ol></div>
    </div>
  </div>

  <div class=sec id=linksec>
    <div class=sechead><h2>All detected leak links <span class=mut2 id=linkcount></span></h2><span class=pill id=linkpill>0 links</span></div>
    <p class=lead>Every detected URL, grouped by site — most first, ready for takedown.</p>
    <div class=linkactions>
      <button class=btn id=copyall>⧉ Copy all</button>
      <a class=btn id=dlall href="/api/links?fmt=download" title="Just the kept, de-duplicated leak links">⭳ All kept links (.txt)</a>
      <a class=btn id=dldiff href="/api/links?fmt=download&diff=1" title="KEPT (deduped) + RAW pre-clean crawl — diff the two blocks">⭳ De-dup proof — kept vs raw (.txt)</a>
      <button class="btn cardbtn" id=cardbtn>🖼 Results card</button>
      <input id=mailto class=mailin type=email placeholder="email to send links…" autocomplete=off>
      <button class=btn id=mailbtn>✉ Mail links</button>
      <span id=mailmsg class=mailmsg></span>
    </div>
    <div class=feed id=feed hidden></div>
    <div class=lgfull id=groups></div>
  </div>

  <div id=scanconsole class=console>
    <div class=consolehead><span class=chead>▶ deep scan console</span>
      <span class=pill id=scanpill2>running</span>
      <button class=btn id=scancancel>■ Cancel</button></div>
    <div class=cmdbox id=scancmd hidden>
      <div class=cmdhead><span class=ct>⌨ Full run command</span>
        <span class=pill acc>copy to reproduce the exact run</span>
        <button class=btn id=cmdcopy>⧉ Copy command</button></div>
      <pre class=cmdpre id=scancmdpre></pre>
    </div>
    <pre class=scanlog id=scanlog></pre>
  </div>

  <div class=sec id=exportsec>
    <div class=sechead><h2>Collected leak links</h2><span class=pill id=exportpill>0 links</span></div>
    <p class=lead>The de-duplicated list of every collected leak link. Two <b>different</b> downloads:
      the <b>kept links</b> on their own, and a <b>de-dup proof</b> that also appends the raw pre-clean
      crawl so you can diff kept-vs-raw and confirm nothing real was dropped. Both work mid-run.</p>
    <div class=linkactions>
      <button class=btn id=exportload>⟳ Load full list</button>
      <button class=btn id=exportcopy>⧉ Copy all</button>
      <a class=btn id=exportdl href="/api/links?fmt=download" title="Just the kept, de-duplicated leak links">⭳ All kept links (.txt)</a>
      <a class=btn id=exportdiff href="/api/links?fmt=download&diff=1" title="KEPT (deduped) + RAW pre-clean crawl — diff the two blocks">⭳ De-dup proof — kept vs raw (.txt)</a>
    </div>
    <textarea id=exportbox class=exportbox readonly placeholder="Click 'Load full list' to pull every collected link here for copy / diff-test…"></textarea>
  </div>

  <div class=sec id=chatsec hidden>
    <div class=sechead><h2>Ask me anything — leaks, takedowns &amp; next steps</h2><span class=pill acc>DeepSeek</span></div>
    <p class=lead>Questions about the leaks, how takedowns work, or what to do next.</p>
    <div class=chat>
      <div class=clog id=clog></div>
      <div class=qr id=qr></div>
      <div class=cform><input id=cin placeholder="Ask about the leaks or getting them removed…" autocomplete=off><button id=csend>➤</button></div>
    </div>
  </div>
</div>
<div class=cardpop id=cardpop>
  <div class=cardbox>
    <div class=cardrow><b>Your leak-scan results card</b><button class=btn id=cardclose>✕</button></div>
    <img id=cardimg alt="Leak scan results card">
    <div class=cardrow><span class=mut>Save it or share it — the QR opens this live report.</span>
      <a class="btn cardbtn" id=carddl download>⭳ Download</a></div>
  </div>
</div>
<div class=toast id=toast></div>
<div class=mile id=mile></div>
<footer id=foot>—</footer>
<script>
const D=document,$=id=>D.getElementById(id),ce=t=>D.createElement(t),fmt=n=>Math.round(n).toLocaleString('en-US'),nw=s=>(s||'').replace(/^www\./,''),_BL='target=_blank rel="noopener nofollow"';
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
let JOB=(location.pathname.match(/^\/s\/([A-Za-z0-9_-]{6,24})/)||[])[1]||'';
function api(path,params){const p=new URLSearchParams(params||{});if(JOB)p.set('job',JOB);const qs=p.toString();return path+(qs?('?'+qs):'');}
let DM={},PREFIX='',featInit=false,PHASE='',REPLAY=false,domCount={},repPages=0,_byDom={},_doms=[],_lastRep=null,_lastAssets=null,_assetsReady=false,_assetSig='',_donePolls=0,_wasScan=false,_esDrop=false,_pollId=0,_cardAutoSaved='',_cardPopped=false,_sGen=0,_lastSeq=-1,es=null;
const _isSD=()=>D.body.classList.contains('scandone'),_canRep=()=>PHASE==='done'&&((!_wasScan&&!_isSD())||_esDrop);
const _scanTimers=[];
function _scanT(f,m){const i=setTimeout(f,m);_scanTimers.push(i);return i;}
const odo={},_odoA={},_inV={},lastScan={running:false,handle:'',status:'',progress:''},_ld={},U=window.__U;
let _frOn=false,_frRaf=0,_pSt=null,_pAst=null,_wSS=false,_wGD=false,_pPulse=null,_pTst=null,_pExp=null,_visIO=null,_tileIO=null,_panIO=null,_fitCv=null,_cardUrl='',_scanAC=typeof AbortController==='function'?new AbortController():null;
const _imgC=new Map();
function _syncVis(){D.body.classList.toggle('tab-hidden',Boolean(D.hidden));}
function _initVis(){
  _syncVis();
  if(D.addEventListener)D.addEventListener('visibilitychange',_syncVis);
  if(typeof IntersectionObserver==='function'){
    _visIO=new IntersectionObserver(es=>{for(const e of es){const el=e.target,on=Boolean(e.isIntersecting);if(el.id)_inV[el.id]=on;el.classList.toggle('in-view',on);}});
    ['live','sessionssec','progwrap','stats','livewall','bars','shotgrid','feed'].forEach(id=>{const el=$(id);if(el)_visIO.observe(el);});
    _tileIO=new IntersectionObserver(es=>{for(const e of es){const el=e.target,on=Boolean(e.isIntersecting);el._vis=on;if(!on)el.classList.remove('an');}});
    const near=p=>[p,p.previousElementSibling,p.nextElementSibling].some(x=>x&&x._inV),all=on=>()=>D.querySelectorAll('.gspanel').forEach(p=>_hydPanel(p,on||near(p)));
    _panIO=new IntersectionObserver(es=>{es.forEach(e=>{e.target._inV=e.isIntersecting;});all()();},{rootMargin:'250px 320px'});
    window.onbeforeprint=all(1);window.onafterprint=all();   // paper shows the whole strip
  }
  [['livewall','an'],['shotgrid','an'],['feed','flash'],['stats','pulse'],['mile','show']].forEach(([id,c])=>{
    const el=$(id);if(el&&el.addEventListener)el.addEventListener('animationend',e=>{const t=e.target;if(t&&t.classList)t.classList.remove(c);});
  });
}
const _pWall=[],_pShot=[];
function _tx(el,v){if(el&&el.textContent!==v)el.textContent=v;}
function _stW(el,w){if(el&&el.style.width!==w)el.style.width=w;}
function _schedCommit(isAnim){
  if(_frOn)return;_frOn=true;
  const id=typeof requestAnimationFrame==='function'?requestAnimationFrame(_flushFrame):0;
  if(!id&&!isAnim){_frOn=false;_flushFrame(performance.now());}
  else _frRaf=id;
}
function _flushNow(){if(_frOn){if(_frRaf&&typeof cancelAnimationFrame==='function')cancelAnimationFrame(_frRaf);_flushFrame(performance.now());}}
function _flushFrame(t){
  _frOn=false;_frRaf=0;let more=0;
  try{more=_flushParts(t);}
  finally{   // a renderer that throws must not strand what is still queued behind it
    const hasWork=_wSS||_wGD||_pSt||_pAst||_pWall.length||_pShot.length||_pPulse||_pTst!==null||_pExp!==null||(typeof _scanDirty==='function'&&_scanDirty());
    if(more||hasWork)_schedCommit(Boolean(more&&!hasWork));
  }
}
function _flushParts(t){
  if(typeof _flushScan==='function')_flushScan(0);
  if(_pSt){
    const st=_pSt;_pSt=null;
    if(typeof applyReport==='function'){if(st.report)applyReport(st.report,st.by_domain);setStatus(st);}
  }
  if(_pAst&&typeof applyAssets==='function'){const a=_pAst;_pAst=null;applyAssets(a);}
  if(_pWall.length&&typeof _flushWall==='function')_flushWall(_pWall.splice(0));
  if(_pShot.length&&typeof _flushShots==='function')_flushShots(_pShot.splice(0));
  if(_wSS&&typeof renderSiteShotGrids==='function'){_wSS=false;renderSiteShotGrids();}
  if(_wGD&&typeof renderGoogleDeep==='function'){_wGD=false;renderGoogleDeep();if(_lastRep){const r=_lastRep;if((r.cse_sites&&r.cse_sites.length)||(r.top_leaks&&r.top_leaks.length))_need('actions',()=>renderGoogleAlso(_lastRep),1);else{const b=$('galsosec');if(b&&!b.hidden)b.hidden=true;}}}
  let more=0;
  for(const id in _odoA){
    const a=_odoA[id],k=Math.max(0,Math.min(1,(t-a.t0)/800)),v=a.from+(a.to-a.from)*(1-Math.pow(1-k,3));
    a.cur=v;a.el.textContent=fmt(v);
    if(k<1)more=1;else delete _odoA[id];
  }
  if(_pPulse){const p=_pPulse;_pPulse=null;if(!D.hidden&&_inV.stats)p.classList.add('pulse');}
  if(typeof _flushScan==='function')_flushScan(1);
  if(_pTst!==null){
    const tm=_pTst;_pTst=null;const tel=$('toast');
    if(tel){if(tm===false)tel.classList.remove('show');else{_tx(tel,tm);tel.classList.add('show');}}
  }
  if(_pExp!==null&&typeof _flushExp==='function')_flushExp();
  return more;
}
let _rl=0;
const _KEEP=['scanhandle','scanaliases','mailto','askinput','cin'],_RETRY='Could not load — check your connection and tap again';
function _reload(){try{const now=Date.now();if(now-(+sessionStorage.lk_rl||0)<15000)return false;sessionStorage.lk_rl=now;
    sessionStorage.lk_keep=JSON.stringify({p:location.pathname,v:_KEEP.map(i=>$(i).value||''),o:['optnocse','optnovar'].map(i=>$(i).getAttribute('aria-pressed'))});}catch(e){}
  _rl=1;toast('App updated — reloading…');setTimeout(()=>location.reload(),600);return true;}
function _restore(){try{const k=JSON.parse(sessionStorage.lk_keep||'null');delete sessionStorage.lk_keep;if(!k||k.p!==location.pathname)return;
  _KEEP.forEach((i,n)=>{if(k.v[n]&&!$(i).value)$(i).value=k.v[n];});['optnocse','optnovar'].forEach((i,n)=>{if(k.o[n])$(i).setAttribute('aria-pressed',k.o[n]);});}catch(e){}}
function _stale(u){return fetch('/static/'+u,{cache:'no-store'}).then(r=>r.status===410&&(!!_rl||_reload())).catch(()=>false);}
// Failed load: one retry after 400 ms, then rejects (true = the page is being replaced, say nothing).
function _get(c,u,mk){return _ld[c]||(_ld[c]=new Promise((r,j)=>{let n=0;const go=()=>{const e=mk();e.onload=()=>r(1);
  e.onerror=()=>{e.remove();_stale(u).then(st=>{if(!st&&!n++)setTimeout(go,400);else{delete _ld[c];j(st);}});};D.head.appendChild(e);};go();}));}
function _ldCSS(k){const u=U&&U['css_'+k];return u?_get('c'+k,u,()=>{const l=ce('link');l.rel='stylesheet';l.href='/static/'+u;return l;}).catch(()=>0):Promise.resolve(1);}
function _ldJS(k){const u=U&&U[k];return u?_get(k,u,()=>{const s=ce('script');s.src='/static/'+u;return s;}):Promise.resolve(1);}
function _need(k,f,quiet){return!U||!U[k]?f():Promise.all([_ldCSS(k),_ldJS(k)]).then(f,st=>{if(!st&&!quiet)toast(_RETRY);});}
function _auto(k,f){Promise.all([_ldCSS(k),_ldJS(k)]).then(a=>a[0]||Promise.reject(0)).then(f,st=>{if(!st)setTimeout(()=>_auto(k,f),8000);});}
function _form(){return Promise.all([_ldCSS('landing'),_ldCSS('scan'),_ldJS('sessions'),_ldJS('scan')]).then(a=>a.every(Boolean)||Promise.reject(0));}
function _idleForm(){const p=$('scanpanel');p.style.visibility='hidden';_form().then(()=>{p.style.visibility='';},st=>{if(!st)setTimeout(_idleForm,8000);});}
function setPhase(p){if(p===PHASE)return;PHASE=p;
  const cl=D.body.classList;cl.remove('phase-idle','phase-scanning','phase-done');cl.add('phase-'+p);
  if(p!=='done')cl.remove('scanopen');
  if(p==='scanning'){_wasScan=true;_armPoll();const w=$('livewall');
    if(w&&!w.querySelector('.wtile')&&!w.querySelector('.wallempty')){
      const d=ce('div');d.className='wallempty';d.textContent='◗ warming up — images appear here as the crawler pulls them…';w.appendChild(d);}}
}
function toast(m){_pTst=m;_schedCommit();clearTimeout(toast._t);toast._t=setTimeout(()=>{_pTst=false;_schedCommit();},2600)}
function showShare(){if(JOB)$('sharebtn').hidden=false;}
let _exportWired=false;
function wireExport(){
  const dl=api('/api/links',{fmt:'download'}),df=api('/api/links',{fmt:'download',diff:'1'});
  $('exportdl').href=dl;$('exportdiff').href=df;
  if($('dlall'))$('dlall').href=dl;if($('dldiff'))$('dldiff').href=df;
  if(_exportWired)return;_exportWired=true;
  $('exportload').onclick=()=>_need('actions',()=>loadExport());
  $('exportcopy').onclick=()=>_need('actions',()=>copyExportLinks());
}

/*@split:sessions*/
const TOK=new URLSearchParams(location.search).get('t')||'';
function sessLink(slug){return '/s/'+slug+(TOK?('?t='+encodeURIComponent(TOK)):'');}
function renderSessions(list){
  const box=$('sesslist');if(!box)return;
  const groups={running:[],queued:[],done:[]};
  (list||[]).forEach(s=>{(groups[s.state]||groups.done).push(s);});
  const pill=$('sesspill');
  if(pill)pill.textContent=(groups.running.length?groups.running.length+' running':'idle')+
    (groups.queued.length?(' · '+groups.queued.length+' queued'):'')+
    (groups.done.length?(' · '+groups.done.length+' done'):'');
  const labels={running:'▶ Running now',queued:'⏳ Queued',done:'✓ History'};
  let html='';
  ['running','queued','done'].forEach(g=>{
    if(!groups[g].length)return;
    html+='<div class=sessgrouphd>'+labels[g]+' · '+groups[g].length+'</div>';
    groups[g].forEach(s=>{
      const tot=(s.total!=null&&s.total>0)?(fmt(s.total)+' leaks'):'';
      const meta=[tot,(g!=='done'?(s.status||''):''),(s.viewers>0?(s.viewers+' watching'):'')].filter(Boolean).join('  ·  ')||'—';
      const cls=g==='running'?'run':(g==='queued'?'queue':'');
      const badge=g==='running'?'<span class="sessbadge run">LIVE</span>':
                  g==='queued'?'<span class="sessbadge queue">QUEUED</span>':'<span class="sessbadge done">DONE</span>';
      html+=`<div class="sessrow ${cls}" data-slug="${esc(s.slug)}">`+
        `<span class=sessdot></span>`+
        `<div class=grow><div class=sesshandle><span class=at>@</span>${esc(s.handle)}</div>`+
        `<div class=sessmeta>${esc(meta)}</div></div>`+
        badge+
        `<a class=sessopen href="${sessLink(s.slug)}">Open ↗</a>`+
        `<button class=sessdel data-del="${esc(s.slug)}" title="Cancel if running, then delete this scan and its data">✕</button>`+
      `</div>`;
    });
  });
  box.innerHTML=html||'<div class=mut2>No scans yet — start one above.</div>';
}
let _sessSig='';
function loadSessions(force){
  const sec=$('sessionssec');
  if(JOB){if(_ld._si){clearInterval(_ld._si);_ld._si=0;}if(sec)sec.hidden=true;return;}
  if(sec)sec.hidden=false;
  if(!force&&typeof document!=='undefined'&&document.hidden)return;
  fetch(api('/api/sessions')).then(r=>r.ok?r.text():'').then(t=>{
    if(JOB||!t||(!force&&t===_sessSig))return;_sessSig=t;
    renderSessions(JSON.parse(t));
  }).catch(()=>{});
}
document.addEventListener('click',e=>{
  const b=e.target.closest('.sessdel');if(!b)return;
  const slug=b.getAttribute('data-del'),row=b.closest('.sessrow');
  const who=row?row.querySelector('.sesshandle').textContent.trim():slug;
  if(!confirm('Delete the scan for '+who+'?\n\nThis cancels it if it is running and permanently removes its crawl data. This cannot be undone.'))return;
  b.disabled=true;b.textContent='…';
  fetch('/api/sessions/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({slug:slug})})
    .then(r=>r.json()).then(j=>{
      if(j&&j.ok){if(row)row.remove();try{toast('Scan deleted 🗑')}catch(_){}loadSessions(true);}
      else{b.disabled=false;b.textContent='✕';try{toast('Delete failed: '+((j&&j.error)||'?'))}catch(_){}}
    }).catch(()=>{b.disabled=false;b.textContent='✕';});
});
const SCAN_OPTS={no_cse:'optnocse',no_variations:'optnovar'};
const optOn=id=>$(id).getAttribute('aria-pressed')==='true';
if(!window._sfWired){
  window._sfWired=1;
  $('scanhandle').addEventListener('keydown',e=>{if(e.key==='Enter')$('scango').click()});
  $('scanaliases').addEventListener('keydown',e=>{if(e.key==='Enter')$('scango').click()});
  $('scanhandle').addEventListener('input',()=>{['css_report','css_scan','report','scan'].forEach(k=>{if(U&&U[k]){const l=ce('link');l.rel='preload';l.as=k[3]==='_'?'style':'script';l.href='/static/'+U[k];D.head.appendChild(l);}});},{once:true});
  Object.values(SCAN_OPTS).forEach(id=>{const b=$(id);
    b.onclick=()=>{const on=!optOn(id);b.setAttribute('aria-pressed',String(on));
      toast(on?(id==='optnocse'?'Google CSE evidence off for this scan':'Alias variations off — typed names only')
             :(id==='optnocse'?'Google CSE evidence on':'Alias variations on'));};});
  $('scango').onclick=async()=>{
    const h=$('scanhandle').value.trim();if(!h)return toast('Enter a handle');
    const aliases=$('scanaliases').value.split(',').map(s=>s.trim()).filter(Boolean);
    const opts={no_cse:optOn('optnocse'),no_variations:optOn('optnovar')};
    $('scango').disabled=true;
    // The scan runs on the server once posted: a stale or failed bundle must open its page, never reload '/' or say it failed.
    if(_rl)return;_rl=1;
    const mods=Promise.all([_ldCSS('report'),_ldCSS('scan'),_ldJS('report'),_ldJS('scan')]).then(a=>a.every(Boolean),()=>false);
    let j,ok;
    try{const r=await fetch('/api/scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({handle:h,aliases},opts))});j=await r.json();ok=!j.ok||await mods;}
    catch(e){return toast('Could not start the scan');}
    finally{if(ok!==false){_rl=0;$('scango').disabled=false;}}
    if(!j.ok)return toast(j.error==='busy'?(j.msg||'All scan slots are busy — try again shortly'):(j.error||'Could not start'));
    if(!ok){location.href=j.share||('/s/'+j.slug);return;}
    JOB=j.slug;history.pushState({},'',j.share||('/s/'+JOB));if(_ld._si){clearInterval(_ld._si);_ld._si=0;}showShare();wireExport();
    {const _ss=$('sessionssec');if(_ss)_ss.hidden=true;}
    lastScan.running=true;lastScan.handle=h;resetReportTiles();$('scanlog').textContent='';$('scancmd').hidden=true;
    document.body.classList.remove('scandone');
    setPhase('scanning');
    setTimeout(()=>{const t=$('stats')||$('livewallsec');if(t)t.scrollIntoView({behavior:'smooth',block:'start'});},120);
    openStream();
    streamScan();
  };
}
/*@end:sessions*/

/*@split:report*/
function shortUrl(u){try{const x=new URL(u),s=nw(x.hostname)+x.pathname;return s.length>52?s.slice(0,50)+'…':s}catch(e){return u}}
function icon(k){return k==='video'?'🎬':k==='image'?'🖼':k==='page'?'📄':'🔗'}
function asset(src,w){return '/asset?p='+encodeURIComponent(src)+(w?'&w='+w:'')}
function cap1(s){s=String(s||'');return s?s[0].toUpperCase()+s.slice(1):''}
function hostOf(u){try{return nw(new URL(u).hostname)}catch(e){return ''}}
function hostLink(dom,url){const d=nw(dom),h=url||(d?'https://'+d:'');return h?`<a class=hostln href="${esc(h)}" target=_blank rel="noopener noreferrer nofollow" onclick="event.stopPropagation()">${esc(d||h)}</a>`:'';}
function shareLink(){return (location.host==='72.62.92.114:6767'?'https://jackbase.me/leakscan':location.origin)+'/s/'+JOB;}
// Safari only copies inside the tap itself, so these two are not lazy.
async function copyText(t){
  try{await navigator.clipboard.writeText(t);return true;}catch(e){}
  const a=ce('textarea');a.value=t;a.readOnly=true;
  a.style.cssText='position:fixed;top:0;left:0;opacity:0;font-size:16px';D.body.appendChild(a);
  a.focus();a.select();a.setSelectionRange(0,t.length);
  let ok=false;try{ok=D.execCommand('copy');}catch(e){}
  a.remove();return ok;
}
async function copyShareLink(){if(!JOB)return;const url=shareLink();
  toast(await copyText(url)?'Report link copied — anyone can open it to watch live':'Copy blocked — '+url);}
if(featInit&&Object.values(DM).some(Boolean))_need('actions',()=>renderDM(DM),1);
[['copyall','actions',()=>copyLinks('')],['mailbtn','actions',()=>sendMailLinks()],['sharebtn','',()=>copyShareLink()],['cardbtn','card',()=>buildCard()]].forEach(([id,k,f])=>{$(id).onclick=()=>_need(k,f);});
const _revU=u=>u&&URL.revokeObjectURL&&URL.revokeObjectURL(u);
const _hidePop=()=>{$('cardpop').classList.remove('show');const im=$('cardimg');if(im)im.removeAttribute('src');_revU(_cardUrl);_cardUrl='';};
$('cardclose').onclick=_hidePop;$('cardpop').onclick=e=>{if(e.target===$('cardpop'))_hidePop()};
D.addEventListener('keydown',e=>{if(e.key==='Escape')_hidePop()});
$('newscanbtn').onclick=()=>{if(!U)return openScan();_form().then(()=>openScan(),st=>{if(!st)toast(_RETRY);});};
const _isRev=()=>D.body.classList.contains('revealed'),_hasCv=()=>typeof createImageBitmap==='function'&&typeof ce('canvas').getContext==='function';
function _fitThumb(im,w,h,q){
  const v=_fitCv||(_fitCv=ce('canvas')),s=Math.max(w/im.width,h/im.height);v.width=w;v.height=h;
  v.getContext('2d').drawImage(im,(w-im.width*s)/2,0,im.width*s,im.height*s);
  const d=v.toDataURL('image/webp',q);return d.startsWith('data:image/png')?v.toDataURL('image/jpeg',q):d;
}
function _fullSrc(u){
  const v=_imgC.get(u);
  if(v&&v.bl){if(!v.o&&URL.createObjectURL)v.o=URL.createObjectURL(v.bl);if(v.o)return v.o;}
  return u;
}
async function _bmpBlur(u,sz,q){
  let v=!sz&&_imgC.get(u);if(v&&v.b)return v.b;
  const g=_sGen,r=await fetch(u,{headers:{Accept:'image/webp,*/*'},signal:_scanAC?_scanAC.signal:undefined});if(!r.ok)throw 1;
  const bl=await r.blob();if(_sGen!==g)throw 1;
  let o;v={bl:u[0]==='d'?0:bl};
  if(!sz){if(_imgC.size>=240){const k=_imgC.keys().next().value;_revU(_imgC.get(k).o);_imgC.delete(k);}_imgC.set(u,v);}
  try{
    const bm=await createImageBitmap(bl,sz?undefined:{resizeWidth:80,resizeQuality:'low'}),w=bm.width,h=bm.height;
    o=sz&&w<=sz*1.5&&h<=sz*1.5?u:_fitThumb(bm,sz||80,sz||Math.round(80*h/w),q||.72);bm.close();
  }catch(e){   // no bitmap or canvas: show the bytes we already have
    const im=new Image();o=sz?u:_fullSrc(u);await new Promise((ok,no)=>{im.onload=ok;im.onerror=no;im.src=o;});
  }
  if(_sGen!==g){if(!sz&&_imgC.get(u)===v){_revU(v.o);_imgC.delete(u);}throw 1;}
  return v.b=o;
}
function _setBlur(el,u,chk){
  el.dataset.full=u;
  const c=_imgC.get(u),rv=()=>_isRev()||el.closest&&el.closest('.revealed,.show'),v=rv()?_fullSrc(u):(c&&c.b);
  if(v){if(el.getAttribute('src')!==v)el.src=v;return;}
  if(_hasCv()){const g=_sGen;_bmpBlur(u).then(b=>{if(_sGen===g&&(!chk||chk()))el.src=rv()?_fullSrc(u):b;},()=>0);}
  else el.src=u;
}
function _revealEl(im){const u=im&&im.dataset&&(im.dataset.full||im.dataset.src);if(!u)return;const s=_fullSrc(u);if(im.getAttribute('src')!==s)im.src=s;}
function _revealAll(){
  D.querySelectorAll('#livewall .wtile img[data-full]').forEach(_revealEl);
  D.querySelectorAll('#siteshotgrids .gspanel img[data-src]').forEach(im=>{if(im.getAttribute('src'))_revealEl(im);});
}
function setNum(id,target,instant){
  const el=$(id);if(!el)return;const cur=odo[id]||0;
  if(target===cur||instant){delete _odoA[id];odo[id]=target;_tx(el,fmt(target));return;}
  const prev=_odoA[id],from=prev?prev.cur:cur;
  odo[id]=target;_odoA[id]={el,from,to:target,t0:performance.now(),cur:from};
  if(!prev)el.textContent=fmt(from);
  _schedCommit(true);
}

$('reveal').addEventListener('change',e=>{const on=e.target.checked;D.body.classList.toggle('revealed',on);if(on)_revealAll();});

const _barMap=new Map();let _barsSig='';
function renderBars(domains){
  const wrap=$('bars');if(!wrap)return;
  const top=domains.slice(0,22),sig=top.map(d=>d.domain+':'+d.n).join(',');
  if(sig===_barsSig&&wrap.children.length===top.length)return;
  _barsSig=sig;
  const lmax=Math.log((domains.length?domains[0].n:1)+1)||1,keep=new Set(top.map(d=>d.domain)),frag=D.createDocumentFragment();
  _barMap.forEach((rec,dm)=>{if(!keep.has(dm)){rec.el.remove();_barMap.delete(dm);}});
  top.forEach((d,i)=>{
    let rec=_barMap.get(d.domain);
    const w=Math.max(4,Math.round(Math.log(d.n+1)/lmax*100))+'%',lbl=fmt(d.n),ns=String(d.n);
    if(!rec){
      const el=ce('div');el.className='bar';el.dataset.d=d.domain;el.dataset.n=ns;el.style.order=i;
      const bl=ce('span');bl.className='bl';bl.textContent=d.domain;
      const bt=ce('span');bt.className='bt';const bi=ce('i');bi.style.width=w;bt.appendChild(bi);
      const bv=ce('span');bv.className='bv';const b=ce('b');b.textContent=lbl;bv.appendChild(b);bv.appendChild(typeof D.createTextNode==='function'?D.createTextNode(' files'):ce('span'));
      el.appendChild(bl);el.appendChild(bt);el.appendChild(bv);
      rec={el,bi,b,w,n:ns,ord:i};_barMap.set(d.domain,rec);frag.appendChild(el);
    }else{
      if(rec.w!==w){rec.w=w;rec.bi.style.width=w;}
      if(rec.n!==ns){rec.n=ns;rec.el.dataset.n=ns;_tx(rec.b,lbl);}
      if(rec.ord!==i){rec.ord=i;rec.el.style.order=i;}
    }
  });
  if(frag.childNodes.length)wrap.appendChild(frag);
}
function domFilesFor(dom){
  if(domCount[dom]!=null)return domCount[dom];
  for(const k in domCount)if(k.endsWith(dom)||dom.endsWith(k))return domCount[k];
  return null;
}

const renderedShots=new Set();
function _shotPill(){const g=$('shotgrid');if(g&&$('shotpill'))$('shotpill').textContent=g.querySelectorAll('.shot').length+' captured';}
/*@end:report*/
/*@split:scan*/
let _pEnd=null,_pLogR=null,_pScM=null,_pMile=null;const _pLog=[],_pFeed=[];
function _scanDirty(){return Boolean(_pEnd||_pLog.length||_pFeed.length||_pLogR!==null||_pScM||_pMile);}
function _flushScan(post){
  if(!post){
    if(_pLogR!==null||_pLog.length)_flushLog();
    if(_pScM){
      const sc=_pScM;_pScM=null;
      if(sc.status!=null){_tx($('scanpill'),sc.status);_tx($('scanpill2'),sc.status);}
      if(typeof renderCmd==='function')renderCmd(sc);
    }
    return;
  }
  if(_pFeed.length)_flushFeed(_pFeed.splice(0));
  if(_pMile){const m=_pMile;_pMile=null;if(!D.hidden)m.classList.add('show');}
  if(_pEnd){
    const s=_pEnd;_pEnd=null;
    if(s.rc===0&&((odo.s_total>0)||(_lastRep&&_lastRep.total>0)))setPhase('done');
    _pTst=s.rc===0?'Scan complete ✓ — CSE evidence kept below':'Scan stopped';
    clearTimeout(toast._t);toast._t=setTimeout(()=>{_pTst=false;_schedCommit();},2600);
    const cx=$('scancancel'),lg=$('scanlog');if(cx){cx.textContent='⧉ Copy log';cx.disabled=false;
      cx.onclick=()=>{navigator.clipboard.writeText(lg.textContent).then(()=>toast('Console log copied')).catch(()=>toast('Select the log to copy'));};}
  }
}
const MILES=[100,500,1000,2500,5000,10000,25000,50000];let mileIdx=0;
function checkMile(t){while(mileIdx<MILES.length&&t>=MILES[mileIdx]){const m=MILES[mileIdx++];if(D.hidden)continue;const el=$('mile');
  _tx(el,'🚨 '+fmt(m)+' leaks detected');el.classList.remove('show');_pMile=el;_schedCommit();}}
const _liveTiles={},_realShotDoms=new Set();
function _dropLiveTile(dom){
  _realShotDoms.add(dom);
  Object.keys(_liveTiles).forEach(k=>{
    if(k===dom||k.endsWith(dom)||dom.endsWith(k)){_liveTiles[k].remove();delete _liveTiles[k];}});
}
function domRepImg(dom){
  const list=(_byDom&&_byDom[dom])||[];
  for(const r of list){if(r&&r.kind==='image'&&r.url)return r.url;}
  for(const r of list){if(r&&r.url&&/\.(jpe?g|png|webp|gif|avif)(\?|$)/i.test(r.url))return r.url;}
  return '';
}
function renderLiveSiteTiles(){
  if(PHASE!=='scanning')return;
  const grid=$('shotgrid');if(!grid)return;
  const frag=D.createDocumentFragment(),an=!D.hidden&&Boolean(_inV.shotgrid);let added=0;
  ((_lastRep&&_lastRep.domains)||[]).forEach(d=>{
    const dom=d.domain;if(!dom||_realShotDoms.has(dom)||_liveTiles[dom])return;
    const img=domRepImg(dom);if(!img)return;
    const c=domFilesFor(dom);
    const el=document.createElement('div');el.className='shot';if(an)el.classList.add('an');
    el.innerHTML=`<img loading=lazy decoding=async src="/media?u=${encodeURIComponent(img)}&w=360">`+
      `<div class=scan></div><div class=stamp>LEAK</div><div class=rv>🔒 click to reveal</div>`+
      `<div class=cap>${hostLink(dom,'')}${c!=null?`<span class=c>${fmt(c)} files</span>`:''}</div>`;
    el.querySelector('img').onerror=()=>{el.remove();delete _liveTiles[dom];_shotPill();};
    el.onclick=()=>el.classList.toggle('show');
    frag.appendChild(el);_liveTiles[dom]=el;added++;
  });
  if(added){
    grid.insertBefore(frag,grid.firstChild);_shotPill();
    const sec=grid.closest('.sec');if(sec&&sec.hidden)sec.hidden=false;
  }
}
/*@end:scan*/
/*@split:report*/
function _flushShots(list){
  const grid=$('shotgrid');if(!grid||!list.length)return;
  const frag=D.createDocumentFragment(),an=!D.hidden&&Boolean(_inV.shotgrid);
  list.forEach(g=>{
    if(typeof _dropLiveTile==='function')_dropLiveTile(g.domain);
    const c=domFilesFor(g.domain),d=ce('div');d.className='shot';if(an)d.classList.add('an');
    d.innerHTML=`<img loading=lazy decoding=async src="${asset(g.src,520)}"><div class=scan></div><div class=stamp>LEAK</div><div class=rv>🔒 click to reveal</div><div class=cap>${hostLink(g.domain,'')}${c!=null?`<span class=c>${fmt(c)} files</span>`:''}</div>`;
    d.querySelector('img').onerror=()=>{d.remove();_shotPill();};
    d.onclick=()=>d.classList.toggle('show');
    frag.insertBefore(d,frag.firstChild);
  });
  grid.insertBefore(frag,grid.firstChild);_shotPill();
}
function renderShots(gallery){
  let i=0;
  gallery.forEach(g=>{
    if(renderedShots.has(g.src))return;renderedShots.add(g.src);
    _scanT(()=>{_pShot.push(g);_schedCommit();},(i++)*130);
  });
}
function evidenceTiles(max){
  const out=[],seen=new Set();max=max||120;
  ((_lastAssets&&_lastAssets.gimages)||[]).forEach(m=>{if(m.src&&!seen.has(m.src)){seen.add(m.src);out.push({src:m.src,host:m.host||''});}});
  ((_lastAssets&&_lastAssets.gallery)||[]).forEach(g=>{const s=g.src?asset(g.src,520):'';if(s&&!seen.has(s)){seen.add(s);out.push({src:s,host:g.domain||''});}});
  return out.slice(0,max);
}
const HERO_FACES=8,_heroSeen=new Set();
function renderHeroFaces(){
  const el=$('herofaces');if(!el)return;
  let shown=el.querySelectorAll('.hf').length;const more=el.querySelector('.hfmore');
  const sz=Math.round(48*Math.min(3,(typeof devicePixelRatio==='number'&&devicePixelRatio)||1)),bmp=_hasCv();
  for(const t of evidenceTiles(HERO_FACES+1)){
    if(shown>=HERO_FACES)break;if(!t.src||_heroSeen.has(t.src))continue;_heroSeen.add(t.src);
    const d=ce('div'),im=ce('img');d.className='hf';im.loading='lazy';im.decoding='async';
    im.onerror=()=>{d.remove();_heroSeen.delete(t.src);};d.appendChild(im);
    if(more)el.insertBefore(d,more);else el.appendChild(d);shown++;
    const req=t.src.startsWith('/asset?')?t.src.replace(/&w=\d+/,'&w='+Math.max(120,sz)):t.src;
    if(bmp){const g=_sGen;_bmpBlur(req,sz,.85).then(s=>{if(_sGen===g)im.src=s;},()=>{if(_sGen===g)im.onerror();});}
    else im.src=req;
  }
  const ex=Math.max(0,((_lastRep&&(_lastRep.direct_media||_lastRep.total))||0)-shown);
  let m=el.querySelector('.hfmore');
  if(shown>=HERO_FACES&&ex>0){if(!m){m=ce('div');m.className='hfmore';el.appendChild(m);}m.textContent='+'+fmt(ex);}else if(m)m.remove();
}
function applyAssets(a){
  if(!a)return;_lastAssets=a;_assetsReady=true;seedWallFromCSE();
  const gal=a.gallery||[],ss=$('shotgrid').closest('.sec');
  if(ss){const h=!(gal.length||evidenceTiles(1).length||wallSeen.size||cseTiles().length||$('siteshotgrids').querySelector('.gspanel'));if(ss.hidden!==h)ss.hidden=h;}
  renderHeroFaces();if(gal.length)renderShots(gal);maybeReplay();
  _wSS=true;_wGD=true;_schedCommit();
}

const _ssPool=[],_ssSeen=new Set(),_ssHC={},SS_PER=12,SS_MIN=5,SS_MAXPANELS=18;
const PREF=['fapelloleaks.com','nudostar.tv','leakedmodels.com','fapello.com','nudogram.com','leakgallery.com','thefappening.plus','fapeza.com','fapexy.com'];
const prefIx=h=>{const p=nw(h).split('.');return PREF.indexOf(p.length>=2?p.slice(-2).join('.'):h);};
// _ssHC counts every image: the panels are ordered by it, not by the capped pool
function feedSiteShot(t){if(!t||!t.src||_ssSeen.has(t.src))return;const h=nw(t.host)||'?';if((_ssHC[h]=(_ssHC[h]||0)+1)>SS_PER||_ssPool.length>=720&&prefIx(h)<0)return;_ssSeen.add(t.src);_ssPool.push(t);}
let _ssTimer=null,_ssChunkTimer=null;
function scheduleSiteShot(){if(!_ssTimer)_ssTimer=setTimeout(()=>{_ssTimer=null;_wSS=true;_schedCommit();},1200);}
function fillPanel(lead,pool){
  const out=lead.slice(0,SS_PER);
  if(out.length<SS_PER){
    const bh={},ord=[];
    (pool||[]).forEach(t=>{if(out.indexOf(t)<0){const h=nw(t.host)||'?';(bh[h]||(ord.push(h),bh[h]=[])).push(t);}});
    let ok=1;while(out.length<SS_PER&&ok){ok=0;for(const h of ord){if(bh[h].length){out.push(bh[h].shift());ok=1;if(out.length>=SS_PER)break;}}}
  }
  for(let i=0;out.length<SS_PER&&lead.length;i++)out.push(lead[i%lead.length]);
  return out;
}
function cseTiles(){
  const out=[],seen=new Set();
  ((_lastAssets&&_lastAssets.gimages)||[]).forEach(m=>{if(m.src&&!seen.has(m.src)){seen.add(m.src);out.push({src:m.src,host:nw(m.host),page:m.page||(m.host?'https://'+m.host:'')});}});
  ((_lastAssets&&_lastAssets.cse)||[]).forEach(c=>{const s=c.src?asset(c.src,300):'';if(s&&!seen.has(s)){seen.add(s);out.push({src:s,host:'',page:''});}});
  return out;
}
function _hydPanel(p,on){
  if(p._on===on)return;p._on=on;
  p.querySelectorAll('img[data-src]').forEach(im=>{if(on)_setBlur(im,im.dataset.src,()=>p._on);else im.removeAttribute('src');});
}
function _addPanel(strip,html,attr,val,cls){
  const d=ce('div');d.innerHTML=html;const p=d.firstElementChild;if(!p)return;
  if(cls)p.classList.add(cls);p.setAttribute(attr,val);
  if(D.body.classList.contains('revealed'))p.classList.add('revealed');
  strip.insertBefore(p,strip.firstChild);strip.hidden=false;
  p.addEventListener('load',e=>{const i=e.target,t=i.parentNode.style;if(!t.aspectRatio)t.aspectRatio=i.naturalWidth+'/'+i.naturalHeight;},true);
  if(_panIO)_panIO.observe(p);else _hydPanel(p,true);
}
function renderCseShots(strip){
  if(!strip)return;const tiles=cseTiles();if(!tiles.length)return;
  const h=(_lastRep&&_lastRep.handle)||'',qv=[h+' leaked',h+' nudes',h+' leaks'];
  for(let i=0;i<2&&i*SS_PER<tiles.length;i++){
    const k='cse'+i,sl=tiles.slice(i*SS_PER,i*SS_PER+SS_PER);
    if(strip.querySelector('.gspanel[data-cse="'+k+'"]'))continue;
    if(sl.length<Math.min(SS_MIN,tiles.length))break;
    _addPanel(strip,gMasonryPanel(qv[i%3],fillPanel(sl,tiles.concat(_ssPool)),h),'data-cse',k,'cseshot');
  }
}
function renderSiteShotGrids(){
  const strip=$('siteshotgrids');if(!strip)return;
  const before=strip.children.length;
  renderCseShots(strip);
  if(strip.children.length>before){
    if(strip.hidden)strip.hidden=false;enableDrag(strip);if(strip._dragged)strip.scrollLeft=0;
    if(!renderedShots.size)_tx($('shotpill'),strip.querySelectorAll('.gspanel').length+' generated');
    if(_ssPool.length>=SS_PER){_wSS=true;_schedCommit();}
    return;
  }
  const handle=(_lastRep&&_lastRep.handle)||'';
  if(_ssPool.length<SS_PER){if(strip.querySelector('.gspanel')&&strip.hidden)strip.hidden=false;return;}
  const bh={};_ssPool.forEach(t=>{const h=nw(t.host);if(h)(bh[h]=bh[h]||[]).push(t);});
  const ok=h=>bh[h].length>=SS_MIN&&!strip.querySelector('.gspanel[data-host="'+CSS.escape(h)+'"]');
  const ks=Object.keys(bh),pref=ks.filter(h=>prefIx(h)>=0&&ok(h)).sort((a,b)=>prefIx(a)-prefIx(b)),rest=ks.filter(h=>prefIx(h)<0&&ok(h)).sort((a,b)=>_ssHC[b]-_ssHC[a]);
  const room=Math.max(0,SS_MAXPANELS-strip.querySelectorAll('.gspanel:not(.cseshot)').length);
  const order=rest.slice(0,Math.max(0,room-pref.length)).concat(pref);
  if(order.length){
    const h=order[0];
    _addPanel(strip,gMasonryPanel(handle+' '+h.split('.')[0],fillPanel(bh[h],_ssPool.filter(t=>nw(t.host)!==h)),handle),'data-host',h);
  }
  if(order.length>1){_wSS=true;_schedCommit();}
  if(strip.querySelector('.gspanel')){if(strip.hidden)strip.hidden=false;enableDrag(strip);}else{if(!strip.hidden)strip.hidden=true;return;}
  if(strip.children.length>before&&strip._dragged)strip.scrollLeft=0;
  if(!renderedShots.size)_tx($('shotpill'),strip.querySelectorAll('.gspanel').length+' generated');
}

const G_LOGO='<b>G</b><b>o</b><b>o</b><b>g</b><b>l</b><b>e</b>',_ssStamps=['','7 hours ago','','a day ago','','','5 hours ago','2 days ago','','','12 hours ago','3 days ago'];
const _svg=(w,h,v,b)=>`<svg width=${w} height=${h} viewBox="0 0 ${v}" ${b}</svg>`;
const _IC_SIG=_svg(18,12,'18 12','fill=#fff><path d="M0 8.5h3v3.5H0zm5-3h3V12H5zm5-2.7h3V12h-3zM15 0h3v12h-3z"/>');
const _IC_WIFI=_svg(17,12,'17 12','fill=#fff><path d="M8.5 9.4a1.6 1.6 0 100 3.2 1.6 1.6 0 000-3.2zm0-4.6c1.9 0 3.6.8 4.9 2L14.9 5A9 9 0 002.1 5l1.5 1.8a7 7 0 014.9-2zm0-4.6A12 12 0 00.2 3.5l1.5 1.6A9.7 9.7 0 0115.3 5l1.5-1.6A12 12 0 008.5.2z"/>');
const _IC_BATT=_svg(26,13,'26 13','><rect x=.5 y=.5 width=22 height=12 rx=3 fill=none stroke=#fff stroke-opacity=.45 /><path fill=#fff d="M2 2h19v9H2zm21.5 2h2v5h-2z"/>');
const _IC_MAG=_svg(17,17,'24 24','fill=#9aa0ac><path d="M15.5 14h-.8l-.3-.3a6.5 6.5 0 10-.7.7l.3.3v.8l5 5 1.5-1.5-5-5zm-6 0a4.5 4.5 0 110-9 4.5 4.5 0 010 9z"/>');
const _IC_MIC=_svg(14,18,'24 24','fill=#e8eaed><path d="M12 14a3 3 0 003-3V5a3 3 0 00-6 0v6a3 3 0 003 3zm5-3a5 5 0 01-10 0H5a7 7 0 006 6.9V21h2v-3.1A7 7 0 0019 11h-2z"/>');
const _IC_LENS=_svg(17,17,'24 24','fill=none stroke=#e8eaed stroke-width=2><circle cx=12 cy=12 r=3 /><path d="M4 8V6a2 2 0 012-2h2m12 4V6a2 2 0 00-2-2h-2M4 16v2a2 2 0 002 2h2m12-4v2a2 2 0 01-2 2h-2"/>');
const _IC_BELL=_svg(19,19,'24 24','fill=#e8eaed><path d="M12 22a2 2 0 002-2h-4a2 2 0 002 2zm6-6v-5a6 6 0 00-5-5.9V4h-2v1.1A6 6 0 006 11v5l-2 2v1h16v-1z"/>');
function gMobHead(q,act){
  act=act||'Images';
  const tabs=['AI Mode','All','Images','Videos','News','Short vid…'].map(t=>`<span class="${t===act?'on':''}">${t}</span>`).join('');
  return `<div class=gs><span class=gc>13:33 <i>🌙</i></span><span class=gy>${_IC_SIG}${_IC_WIFI}${_IC_BATT}</span></div>`+
    `<div class=gb><span class=gslogo>${G_LOGO}</span><span class=gr>${_IC_BELL}<span class=gd></span><span class=ga></span></span></div>`+
    `<div class=gq>${_IC_MAG}<span>${esc(q)}</span>${_IC_MIC}${_IC_LENS}</div><div class=g2>${tabs}</div>`+
    `<div class=gf><b>SafeSearch</b><span class="sp on">&#10003; Off</span><span class=sp>Blur</span><span class=sp>Filter</span><span class=sk>&#8942;</span></div>`;
}
function favFor(dom){const d=nw(dom||'x'),pal=['#8ab4f8','#f28b82','#fdd663','#81c995','#c58af9','#78d9ec','#ff8bcb','#f6ae5c'];
  return {c:pal[[...d].reduce((a,ch)=>a+ch.charCodeAt(0),0)%8],l:(d[0]||'x').toUpperCase()};}
function gMasonryPanel(q,tiles,handle){
  const nm=cap1(handle),caps=['Leaks','Nudes','Panty Strip Tease','Showing Full Body','OnlyFans Sextape','Nude Pics','Leaked','tiktok Porn Video'];
  const cells=tiles.map((t,i)=>{
    const src=nw(t.host),lk=t.page||t.src||'',st=_ssStamps[i%12];
    return (lk?`<a class=gscell href="${esc(lk)}" ${_BL}>`:`<div class=gscell>`)+`<div class=gsthumb><img decoding=async data-src="${t.src}"><span class=lock>🔒</span>`+
      (st?`<span class=gm>${st}</span>`:'')+`</div><div class=gx>${esc(nm+' '+caps[i%8])}</div>`+
      (src?`<div class=gu>${esc(cap1(src))}</div>`:`<div class="gu mut">${esc(nm)}</div>`)+(lk?'</a>':'</div>');
  }).join('');
  return `<div class="gspanel gsmob"><div class=gp>${gMobHead(q)}<div class=gsm>${cells}</div><div class=gl>${_IC_MAG}<span>${esc(q)}</span></div></div></div>`;
}
function gWebPanel(q,rows){
  const rr=rows.map(r=>{const d=nw(r.dom),f=favFor(d);
    return `<a class=gwrow href="${esc(r.url)}" ${_BL}><div class=wt><span class=wf style="background:${f.c}">${f.l}</span>`+
      `<div class=ws><span class=wn>${esc(cap1(d.split('.')[0]))}</span><span class=wu>https://www.${esc(d)}</span></div><span class=wk>&#8942;</span></div>`+
      `<span class=wi>${esc(r.title)}</span><div class=wp>${esc(r.snip)}</div></a>`;
  }).join('');
  return `<div class="gspanel gsmob"><div class=gp>${gMobHead(q,'All')}<div class=wl>${rr}</div>`+
    `<div class=gn><span class=wb>&#8249;</span><div class=wi2>${_IC_MAG}<span>${esc(q)}</span>${_IC_MIC}</div><span class=wb>&#8943;</span></div></div></div>`;
}
function orgRows(rep){
  const h=rep.handle||'',out=[],seen=new Set();
  const push=(url,dom,title,occ,snip)=>{if(!url||!dom||seen.has(dom))return;seen.add(dom);out.push({url,dom,title,snip:(occ?fmt(occ)+' items indexed · ':'')+snip});};
  (rep.top_leaks||[]).forEach(u=>{const d=hostOf(u);push(u,d,h+' leaks — '+d,0,'Explicit leaked content of @'+h+' surfaced on '+d+' — view the full set …');});
  (rep.cse_sites||[]).forEach(s=>push(s.url||'https://'+s.domain,s.domain,h+' leaked photos & videos — '+s.domain,s.occ,'Indexed page hosting @'+h+"'s leaked content on "+s.domain+' …'));
  (rep.domains||[]).forEach(d=>{const dm=d.domain;if(!dm)return;const bd=(rep.by_domain||{})[dm]||[],pg=bd.find(x=>x&&x.kind==='page')||bd[0];
    push((pg&&pg.url)||'https://'+dm,dm,h+' leaks — '+dm,d.n,'@'+h+"'s leaked content indexed on "+dm+' — '+fmt(d.n||0)+' files …');});
  return out;
}
let _gdeepSig='',_gdeepGen=0,_gdeepRows=null,_gdeepNext=0,_gdeepNP=0,_gdeepH='',_gdeepRep=null,_galsoSig='';
function renderGoogleDeep(){
  const box=$('gsearchsec'),strip=$('gstrip');if(!box||!strip||!_lastRep)return;
  const wv=['leaks','onlyfans leaked','nudes','leaked video','gallery','sextape','xxx','porn'];
  const at=(h,rows,wi)=>gWebPanel(h+' '+wv[wi%8],rows.slice(wi*7,wi*7+7));
  if(_gdeepRows&&_gdeepNext<_gdeepNP){
    const end=Math.min(_gdeepNP,_gdeepNext+2);let ch='';
    for(;_gdeepNext<end;_gdeepNext++)ch+=at(_gdeepH,_gdeepRows,_gdeepNext);
    if(ch)strip.insertAdjacentHTML('beforeend',ch);
    if(_gdeepNext<_gdeepNP||_gdeepRep!==_lastRep){_wGD=true;_schedCommit();}   // a newer report landed while building: look again
    return;
  }
  const rep=_gdeepRep=_lastRep,h=rep.handle||'',rows=orgRows(rep);
  if(!rows.length){if(!box.hidden)box.hidden=true;return;}
  const sig=h+'|'+(rep.google_total||0)+'|'+rows.length+'|'+(rows[rows.length-1]?rows[rows.length-1].dom:'');
  if(sig===_gdeepSig&&strip.children.length>0)return;
  _gdeepSig=sig;++_gdeepGen;const nP=Math.min(24,Math.ceil(rows.length/7));
  $('gslead').innerHTML='Reconstructed from Google’s live index (Custom Search) — every public page where @'+esc(h)+' surfaces, as search-result links. Drag sideways to browse all '+nP+'.';
  const have=strip.children.length;
  let next=have;
  if(have>nP){strip.innerHTML='';next=0;}else if(have>0)strip.children[have-1].outerHTML=at(h,rows,have-1);
  _gdeepH=h;_gdeepRows=rows;_gdeepNP=nP;_gdeepNext=next;
  const end=Math.min(nP,_gdeepNext+2);let ch='';
  for(;_gdeepNext<end;_gdeepNext++)ch+=at(h,rows,_gdeepNext);
  if(ch)strip.insertAdjacentHTML('beforeend',ch);
  if(_gdeepNext<nP){_wGD=true;_schedCommit();}
  enableDrag(strip);if(box.hidden)box.hidden=false;
}
function assetSig(c){return c?(c.gallery||0)+'/'+(c.cse||0)+'/'+(c.grids||0)+'/'+(c.linkcards||0)+'/'+(c.gimages||0):'';}
function refreshAssetsIfGrew(c){
  if(!c)return;const sig=assetSig(c),g=_sGen;if(sig===_assetSig)return;_assetSig=sig;
  if(c.gallery||c.cse||c.grids||c.linkcards||c.gimages)fetch(api('/api/assets')).then(r=>{if(!r.ok)throw 0;return r.json();}).then(a=>{if(_sGen!==g)return;_pAst=a;_schedCommit();}).catch(()=>{if(_sGen===g&&_assetSig===sig)_assetSig='';});
}
function enableDrag(el){
  if(el._dragOn)return;el._dragOn=1;let dn=0,sx=0,sl=0;
  el.onmousedown=e=>{dn=1;el.classList.add('drag');sx=e.pageX;sl=el.scrollLeft};
  addEventListener('mouseup',()=>{dn=0;el.classList.remove('drag')});
  el.onmousemove=e=>{if(dn){el._dragged=1;el.scrollLeft=sl-(e.pageX-sx);}};
}

const _grpMap=new Map(),_topMap=new Map();let _grpSig='',_topSig='',_megaSig='';
function renderGroups(byDomain,domains){
  const wrap=$('groups');if(!wrap)return;
  const sig=domains.map(d=>d.domain+':'+d.n).join(',');
  let dirtyOpen=false;
  _grpMap.forEach(r=>{if(r.det.open&&r.det.dataset.loaded!==r.det.dataset.want)dirtyOpen=true;});
  if(sig===_grpSig&&wrap.children.length===domains.length&&!dirtyOpen)return;
  _grpSig=sig;
  _grpMap.forEach((rec,dm)=>{if(domCount[dm]==null){clearTimeout(rec.det._retryT);rec.det._retryT=null;rec.det.remove();_grpMap.delete(dm);}});
  const frag=D.createDocumentFragment(),ld=(det,q)=>{const g=_sGen;_need('actions',()=>{if(_sGen===g&&det.open)loadDomainLinks(det);},q);};
  domains.forEach((d,i)=>{
    let rec=_grpMap.get(d.domain);
    const ns=String(d.n);
    if(!rec){
      const det=ce('details');det.className='lg';det.setAttribute('data-dom',d.domain);det.dataset.want=ns;
      det.innerHTML=`<summary><span>${d.domain}</span><span class="mut" data-n>· ${fmt(d.n)}</span></summary><ul data-ul></ul>`;
      const nEl=det.querySelector('[data-n]');
      det.addEventListener('toggle',()=>{if(det.open){det._retryN=0;ld(det);}else{clearTimeout(det._retryT);det._retryT=null;}});
      det.style.order=i;
      rec={det,nEl,n:ns,ord:i};_grpMap.set(d.domain,rec);frag.appendChild(det);
    }else{
      const det=rec.det;
      if(rec.n!==ns){rec.n=ns;det.dataset.want=ns;_tx(rec.nEl,'· '+fmt(d.n));}
      if(det.open&&det.dataset.loaded!==ns)ld(det,1);
      if(rec.ord!==i){rec.ord=i;det.style.order=i;}
    }
  });
  if(frag.childNodes.length)wrap.appendChild(frag);
}
function topLinks(byDomain,domains){
  const out=[];
  domains.forEach(d=>{const ls=byDomain[d.domain]||[],pk=ls.find(l=>l.kind!=='page')||ls[0];if(pk)out.push({domain:d.domain,url:pk.url,kind:pk.kind,n:d.n});});
  return out.sort((a,b)=>b.n-a.n).slice(0,14);
}
function renderTop(byDomain,domains){
  const rows=topLinks(byDomain,domains),ol=$('toplist');if(!ol)return;
  const sig=rows.map(r=>r.domain+'|'+r.kind+'|'+r.url+'|'+r.n).join('\n');
  if(sig===_topSig&&ol.children.length===rows.length)return;
  _topSig=sig;
  _tx($('toppill'),rows.length?fmt(rows.length)+' sites':'most-linked');
  const keep=new Set(rows.map(r=>r.domain));
  _topMap.forEach((rec,dm)=>{if(!keep.has(dm)){rec.li.remove();_topMap.delete(dm);}});
  rows.forEach((r,i)=>{
    let rec=_topMap.get(r.domain);
    const ic=icon(r.kind),su=shortUrl(r.url),nf=fmt(r.n),rs=ic+'|'+r.url+'|'+nf;
    if(!rec){
      const li=ce('li');li.setAttribute('data-dom',r.domain);
      li.innerHTML=`<span class=tk>${ic}</span><span class=td>${r.domain}</span><a class=tu href="${r.url}" target=_blank rel=noopener>${su}</a><span class=mut style="flex:0 0 auto" data-n>${nf}</span>`;
      rec={li,k:li.querySelector('.tk'),a:li.querySelector('a.tu'),n:li.querySelector('[data-n]'),sig:rs};
      _topMap.set(r.domain,rec);
    }else if(rec.sig!==rs){
      rec.sig=rs;
      _tx(rec.k,ic);
      if(rec.a){if(rec.a.getAttribute('href')!==r.url){rec.a.setAttribute('href',r.url);rec.a.href=r.url;}_tx(rec.a,su);}
      _tx(rec.n,nf);
    }
    if(ol.children[i]!==rec.li)ol.insertBefore(rec.li,ol.children[i]||null);
  });
}
/*@end:report*/
/*@split:card*/
function cardThumbs(max){const out=[];['#gstrip .gsthumb img','#shotgrid .shot img','#livewall .wtile img'].forEach(sel=>
  [...D.querySelectorAll(sel)].forEach(im=>{const u=(im.dataset&&(im.dataset.full||im.dataset.src))||im.src;if(u&&out.length<max&&!out.includes(u))out.push(u);}));return out.slice(0,max);}
function loadImg(src){return new Promise(res=>{const im=new Image();im.crossOrigin='anonymous';im.onload=()=>res(im);im.onerror=()=>res(null);im.src=typeof _fullSrc==='function'?_fullSrc(src):src;});}
async function buildCard(opts){
  const fd=opts&&opts.done===true,btn=$('cardbtn'),g=_sGen;if(!btn||btn.disabled)return;
  const old=btn.textContent;btn.textContent='building…';btn.disabled=true;
  try{
    const F="-apple-system,'Segoe UI',Roboto,Arial,sans-serif",M="ui-monospace,'SF Mono',Menlo,Consolas,'Roboto Mono',monospace",mn=Math.min,mx=Math.max,fn=(w,s,f)=>w+' '+s+'px '+(f||F);
    const h=((_lastRep&&_lastRep.handle)||lastScan.handle||PREFIX||'creator').replace(/^@/,'').replace(/.*\//,'').replace(/^webscan_/,'');
    const run=!fd&&(PHASE==='scanning'||(lastScan&&lastScan.running));
    const n=(_lastRep&&_lastRep.total)||odo.s_total||0,st=(_lastRep&&_lastRep.domains&&_lastRep.domains.length)||odo.h_sites||0,md=(_lastRep&&_lastRep.direct_media)||odo.s_dm||0;
    const q=(_lastRep&&_lastRep.quote)||mn(500,mx(250,Math.round(n*.13))),mo=(_lastRep&&_lastRep.monthly)||mn(250,mx(200,200+Math.round((q-250)/5)));
    const l0=mn(150,mx(50,n*.008)),l1=mn(300,mx(120,n*.022)),doms=Object.entries(domCount).sort((a,b)=>b[1]-a[1]).slice(0,8);
    const tops=topLinks(_byDom,_doms).slice(0,5).map(r=>r.url),th=(await Promise.all(cardThumbs(10).map(loadImg))).filter(Boolean);
    const su=JOB?shareLink():'',qr=su?await loadImg('/qr?u='+encodeURIComponent(su)+'&sz=8'):null,yieldTask=()=>new Promise(r=>setTimeout(r,0));
    const W=1080,P=64,IW=W-2*P,pY=run?300:290,pH=470,fH=mn(2400,Math.round(pY+pH+358+doms.length*47+(tops.length?66+tops.length*35:0)+(su?136:0)+(qr?284:0)+P));
    const cv=ce('canvas');cv.width=W;cv.height=fH;const c=cv.getContext('2d');
    const rr=(x,y,w,h0,r)=>{c.beginPath();c.roundRect?c.roundRect(x,y,w,h0,r):c.rect(x,y,w,h0);};
    const bx=(x,y,w,h0,r,fl,sk)=>{rr(x,y,w,h0,r);if(fl){c.fillStyle=fl;c.fill();}if(sk){c.strokeStyle=sk;c.lineWidth=2;c.stroke();}};
    const fit=(t,wt,sz,mw)=>{for(let s=sz;s>=14;s-=2){c.font=fn(wt,s);if(c.measureText(t).width<=mw)break;}};
    const tr=(t,mw)=>{if(c.measureText(t).width<=mw)return t;let a=4,b=t.length;while(a<b){const m=(a+b+1)>>1;if(c.measureText(t.slice(0,m)+'…').width<=mw)a=m;else b=m-1;}return t.slice(0,a)+'…';};
    const tx=(t,x,y,col,f,al)=>{if(al)c.textAlign=al;c.fillStyle=col;if(f)c.font=f;c.fillText(t,x,y);};
    const bg=c.createLinearGradient(0,0,0,1920);bg.addColorStop(0,'#191138');bg.addColorStop(.35,'#0f1020');bg.addColorStop(1,'#0f1020');
    c.fillStyle=bg;c.fillRect(0,0,W,fH);
    fit('Leak Scan Results',800,60,IW-(th.length?300:0));tx('Leak Scan Results',W/2,150,'#eef0ff',0,'center');
    c.font=fn(700,46);tx(tr('@'+h,IW-(th.length?260:0)),W/2,208,'#38d9c7');
    if(th.length){
      const sk=(im,cx,cy,sz,ag)=>{c.save();c.translate(cx,cy);c.rotate(ag);c.shadowColor='rgba(0,0,0,.45)';c.shadowBlur=14;c.shadowOffsetY=5;
        bx(-sz/2-7,-sz/2-7,sz+14,sz+22,11,'#fff');c.shadowColor='transparent';c.save();rr(-sz/2,-sz/2,sz,sz,7);c.clip();
        const s=mx(sz/im.width,sz/im.height);c.drawImage(im,-im.width*s/2,-im.height*s/2,im.width*s,im.height*s);c.restore();c.restore();};
      sk(th[0],P+56,158,98,-.13);sk(th[th.length>1?1:0],W-P-56,158,98,.13);
    }
    if(run){c.font=fn(800,26);const bt='⏳ SCAN IN PROGRESS — final count still rising',bw=mn(IW,c.measureText(bt).width+44);bx((W-bw)/2,236,bw,44,22,'#3a2a12','#7a5a1e');tx(bt,W/2,266,'#f5b74e',0,'center');}
    await yieldTask();
    bx(P,pY,IW,pH,22,'#0c0d1c','#2c2e57');
    c.textAlign='left';c.font='500 40px arial,sans-serif';let pen=P+34;
    [...'Google'].forEach((ch,i)=>{tx(ch,pen,pY+62,['#4285F4','#EA4335','#FBBC05','#4285F4','#34A853','#EA4335'][i]);pen+=c.measureText(ch).width;});
    const tW=(IW-124)/5,tH=(pH-158)/2;let ti=0;
    for(let r=0;r<2;r++){
      for(let cl=0;cl<5;cl++){const x0=P+34+cl*(tW+14),y0=pY+110+r*(tH+14),im=th[ti];c.save();rr(x0,y0,tW,tH,12);c.clip();
        if(im){const s=mx(tW/im.width,tH/im.height),dw=im.width*s,dh=im.height*s;c.drawImage(im,x0+(tW-dw)/2,y0+(tH-dh)/2,dw,dh);}
        else{const hu=(ti*43+275)%360,g2=c.createLinearGradient(x0,y0,x0+tW,y0+tH);g2.addColorStop(0,`hsl(${hu},46%,44%)`);g2.addColorStop(1,`hsl(${(hu+40)%360},52%,24%)`);c.fillStyle=g2;c.fillRect(x0,y0,tW,tH);tx('🔒',x0+tW/2,y0+tH/2+9,'rgba(255,255,255,.85)','26px arial','center');c.textAlign='left';}
        c.restore();ti++;}
      await yieldTask();
    }
    let y=pY+pH+72;const hl=fmt(n)+(run?' leaks so far across ':' confirmed leaks across ')+st+' site'+(st===1?'':'s');
    fit(hl,800,46,IW);tx(hl,P,y,'#eef0ff',0,'left');y+=42;
    tx(fmt(md)+' media files identified · takedown €'+fmt(q)+' + €'+fmt(mo)+'/mo',P,y,'#8ea0ff',fn(400,28));y+=58;
    c.font=fn(600,30);doms.forEach(([d,cnt])=>{tx('•  '+tr(d,IW-260),P+4,y,'#dfe2ff',0,'left');tx(fmt(cnt)+' URLs',W-P,y,'#f5b74e',0,'right');y+=47;});y+=20;
    if(tops.length){tx('Top leaks:',W/2,y,'#eef0ff',fn(700,34),'center');y+=44;c.font=fn(400,24);tops.forEach(u=>{tx(tr(u,IW),W/2,y,'#8fb4ff');y+=35;});y+=22;}
    const ls='Loss: €'+l0.toFixed(1)+' – €'+l1.toFixed(1)+' per OnlyFans fan';fit(ls,800,42,IW);y+=18;tx(ls,W/2,y,'#ff6b6b',0,'center');y+=74;
    const igm=(DM.instagram||'').match(/instagram\.com\/([A-Za-z0-9_.]+)/i),ig=igm?igm[1]:(DM.instagram||'').replace(/^@/,'');
    const cta=ig?'DM @'+ig+' on Instagram to get them removed':'DM us to get them removed';fit(cta,800,34,IW);tx(cta,W/2,y,'#38d9c7');y+=44;
    tx('Free scan & how to remove it yourself — or we do it for you.',W/2,y,'#a3a7c9',fn(400,24));y+=30;
    if(su){y+=26;c.font=fn(600,28,M);const ut=tr(su,IW-48),bw=mn(IW,c.measureText(ut).width+56);bx((W-bw)/2,y,bw,94,16,'#141631','#2c2e57');
      tx('Open the full live report',W/2,y+32,'#8ea0ff',fn(700,22),'center');tx(ut,W/2,y+70,'#38d9c7',fn(600,28,M));y+=110;}
    if(qr){const qs=210,qx=(W-qs)/2,qy=y+8;bx(qx-16,qy-16,qs+32,qs+32,20,'#fff');c.drawImage(qr,qx,qy,qs,qs);tx('📱 Scan to open the report',W/2,qy+qs+50,'#a3a7c9',fn(600,22),'center');}
    await yieldTask();
    if(_sGen!==g){btn.textContent=old;btn.disabled=false;return;}
    cv.toBlob(bl=>{if(!bl)return toast('Card failed');
      if(_sGen!==g)return;
      const url=URL.createObjectURL(bl),nm='leakscan-'+h+(run?'-partial':'')+'.png';
      if(opts&&opts.preview===true)return showCardPop(url,nm);
      const a=ce('a');a.href=url;a.download=nm;D.body.appendChild(a);a.click();a.remove();toast('Results card saved 📸');
      if(fd&&_cardPopped===true)showCardPop(url,nm);   // the auto-saved card is the popup too: one build
      else setTimeout(()=>URL.revokeObjectURL(url),4000);},'image/png');
  }catch(e){toast('Card failed: '+(e.message||e));}
  btn.textContent=old;btn.disabled=false;
}
function showCardPop(url,nm){if(_cardUrl&&_cardUrl!==url)_revU(_cardUrl);_cardUrl=url;const im=$('cardimg'),a=$('carddl');a.href=url;a.download=nm;const o=()=>$('cardpop').classList.add('show');im.onload=o;im.src=url;if(im.complete&&im.naturalWidth)o();}
/*@end:card*/

/*@split:report*/
function maybeShowCardPopup(rep){
  if(_cardPopped||!rep||rep.phase==='scanning'||!(rep.total>0)||_cardAutoSaved===(JOB||'x'))return;
  _cardPopped=true;
  _scanT(()=>{if(_cardAutoSaved!==(JOB||'x')){_cardPopped=2;_need('card',()=>buildCard({preview:true,done:true}),1);}},1500);
}
/*@end:report*/

/*@split:scan*/
function _flushFeed(list){
  const feed=$('feed');if(!feed||!list.length)return;
  const take=list.length>60?list.slice(-60):list,frag=D.createDocumentFragment(),fl=!D.hidden&&Boolean(_inV.feed);
  for(let i=take.length-1;i>=0;i--){
    const ev=take[i],r=ce('div');r.className=fl&&i>=take.length-8?'row flash':'row';
    const ic=ce('span');ic.className='ic';ic.textContent=icon(ev.kind);
    const d=ce('span');d.className='d';d.textContent=ev.domain||'';
    const u=ce('span');u.className='u';u.textContent=shortUrl(ev.url);
    r.appendChild(ic);r.appendChild(d);r.appendChild(u);
    if(ev.bucket){const b=ce('span');b.className='b '+ev.bucket;b.textContent=ev.bucket==='LIKELY'?'DMCA':'maybe';r.appendChild(b);}
    frag.appendChild(r);
  }
  feed.insertBefore(frag,feed.firstChild);
  while(feed.children.length>60)feed.removeChild(feed.lastChild);
}
function pushFeed(ev,flash){_pFeed.push(ev);if(_pFeed.length>120)_pFeed.splice(0,_pFeed.length-60);_schedCommit();}
/*@end:scan*/

/*@split:report*/
const wallSeen=new Set(),WALL_MAX=20,WALL_DRIP=140,_wallQ=[],CSE_DRIP=140,REPLAY_MEDIA_CAP=216;
let _wallSlot=0,_wallPump=null,_wallAt=0,_replayDone=[],_replayNext=0,_replayRest=[],_wallCnt=-1;
function wallKey(u){try{const x=new URL(u);return (x.hostname+x.pathname).toLowerCase().replace(/\/+$/,'').replace(/-\d{2,4}x\d{2,4}(\.[a-z0-9]+)$/,'$1');}catch(e){return (u||'').split('?')[0].toLowerCase();}}
function wallCount(){const w=$('livewall'),n=w.querySelectorAll('.wtile').length;if(n!==_wallCnt){_wallCnt=n;_tx($('wallcount'),n+' shown');}const e=w.querySelector('.wallempty');if(n&&e)e.remove();}
function trimWall(){const w=$('livewall');while(w.querySelectorAll('.wtile').length>WALL_MAX)w.removeChild(w.lastElementChild);}
function addWallTile(t){
  const w=$('livewall'),e=w.querySelector('.wallempty');if(e)e.remove();
  t.onclick=()=>{const on=t.classList.toggle('show');if(on)_revealEl(t.querySelector('img'));};
  const ts=w.querySelectorAll('.wtile');
  if(ts.length>=WALL_MAX){
    const top=typeof matchMedia==='function'&&matchMedia('(max-width:720px)').matches?6:ts.length,old=ts[_wallSlot%top];
    t._vis=Boolean(old._vis);if(t._vis&&!D.hidden)t.classList.add('an');
    if(_tileIO){_tileIO.unobserve(old);_tileIO.observe(t);}
    w.replaceChild(t,old);
    if(top<ts.length){
      const old2=ts[top+_wallSlot%(ts.length-top)];
      old._vis=Boolean(old2._vis);old.classList.toggle('an',old._vis&&!D.hidden);
      if(_tileIO){_tileIO.unobserve(old2);_tileIO.observe(old);}
      w.replaceChild(old,old2);
    }
    _wallSlot++;
  }else{if(_inV.livewall&&!D.hidden)t.classList.add('an');if(_tileIO)_tileIO.observe(t);w.appendChild(t);}
  wallCount();
}
function _flushWall(list){
  for(const it of list){
    addWallTile(buildWallTile(it.ev,it.im));
    if(it.img){feedSiteShot({src:it.u||it.im.dataset.full||it.im.getAttribute('src')||'',host:it.ev.domain||'',page:it.ev.url||''});scheduleSiteShot();}
  }
}
// Google image keys stay: every assets update offers those images again
function _wallMark(k){wallSeen.add(k);if(wallSeen.size>4000)for(const x of wallSeen)if(!x.startsWith('cse:')){wallSeen.delete(x);break;}}
function pushWall(ev){
  if((PHASE!=='scanning'&&!REPLAY)||!ev)return;
  if(!ev.imgsrc&&(!ev.url||ev.kind==='page'||ev.kind==='video'))return;
  const k=ev.imgsrc?'cse:'+ev.imgsrc:wallKey(ev.url);if(wallSeen.has(k))return;_wallMark(k);
  if(ev.imgsrc)_wallQ.unshift(ev);else _wallQ.push(ev);
  if(_wallQ.length>2000)_wallQ.length=2000;
  pumpWall();
}
function buildWallTile(ev,im){
  const t=ce('div');t.className='wtile';im.className='wimg';
  if(ev.url){const a=ce('a');a.className='wlink';a.href=ev.url;a.target='_blank';a.rel='noopener nofollow';a.appendChild(im);t.appendChild(a);}else t.appendChild(im);
  t.insertAdjacentHTML('beforeend',`<div class=stamp>${ev.imgsrc?'CSE':'LEAK'}</div><div class=rv>🔒</div><div class=cap><span>${hostLink(ev.domain,ev.url)||(ev.domain||'')}</span></div>`);
  t.onclick=()=>{const on=t.classList.toggle('show');if(on)_revealEl(im);};return t;
}
function addWallImg(ev,im,u){
  _pWall.push({ev,im,u:u||(im.dataset&&im.dataset.full)||(im.getAttribute&&im.getAttribute('src'))||im.src||'',img:true});
  if(_pWall.length>60){const o=_pWall.shift();if(o&&o.img)feedSiteShot({src:o.u||'',host:o.ev.domain||'',page:o.ev.url||''});}
  _schedCommit();
}
function replayWants(ev){
  if(_replayDone.length<REPLAY_MEDIA_CAP)return true;
  const p=[...$('siteshotgrids').querySelectorAll('.gspanel:not(.cseshot)')],h=nw(ev.domain);
  return p.length<SS_MAXPANELS&&!p.some(x=>x.getAttribute('data-host')===h)&&_replayDone.filter(d=>d.ev.domain===ev.domain).length<SS_PER;
}
function _topReplay(arm){
  if(PHASE==='scanning'||_wallQ.length||!_replayRest.length)return;
  while(_replayRest.length){
    const nx=_replayRest.shift();
    if(nx&&replayWants(nx)){
      const k=nx.imgsrc?'cse:'+nx.imgsrc:wallKey(nx.url);
      if(!wallSeen.has(k)){_wallMark(k);_wallQ.push(nx);if(arm)pumpWall();return;}
    }
  }
}
let _wallIn=[];   // still loading: stopped at the next scan, or they hold the browser's few connections and the new images come late
function pumpWall(){
  const off=()=>((PHASE!=='scanning'&&!REPLAY)||!_wallQ.length||(PHASE!=='scanning'&&D.hidden));
  if(_wallPump||off())return;
  const wait=PHASE!=='scanning'&&_wallAt?Math.max(0,45-(performance.now()-_wallAt)):0;
  _wallPump=setTimeout(function step(){
    _wallPump=null;if(off())return;
    _wallAt=performance.now();
    // one image per step, never a burst: every /media call reaches a leak site
    const ev=_wallQ.shift();let delay=WALL_DRIP;
    if(ev.imgsrc){
      const el=ce('img');el.decoding='async';_setBlur(el,ev.imgsrc);addWallImg(ev,el,ev.imgsrc);delay=CSE_DRIP;
    }else if(PHASE!=='scanning'&&!replayWants(ev)){
      const d=_replayDone[_replayNext++%_replayDone.length],el=ce('img'),c=_imgC.get(d.u);
      el.decoding='async';el.dataset.full=d.u;el.src=_isRev()?_fullSrc(d.u):((c&&c.b)||d.u);
      _pWall.push({ev:d.ev,im:el,u:d.u,img:false});if(_pWall.length>60)_pWall.shift();_schedCommit();
    }else{
      const u=`/media?u=${encodeURIComponent(ev.url)}&w=360`,g=_sGen;
      const onFail=()=>{if(_sGen!==g)return;wallSeen.delete(wallKey(ev.url));if(PHASE!=='scanning'&&_replayRest.length){
        while(_replayRest.length){const nx=_replayRest.shift();if(nx&&(nx.imgsrc||replayWants(nx))){pushWall(nx);break;}}}};
      const onOk=src=>{if(_sGen!==g)return;if(PHASE==='scanning'||REPLAY){
        if(PHASE!=='scanning')_replayDone.push({ev,u});
        const el=ce('img');el.decoding='async';el.dataset.full=u;el.src=_isRev()?_fullSrc(u):src;
        addWallImg(ev,el,u);if(PHASE!=='scanning')_topReplay(1);}};
      if(!_isRev()&&_hasCv())_bmpBlur(u).then(onOk,onFail);
      else{const im=new Image();im.decoding='async';im.onload=()=>{im.onload=im.onerror=null;onOk(u);};im.onerror=()=>{im.onload=im.onerror=null;onFail();};im.src=u;_wallIn=_wallIn.filter(x=>!x.complete);_wallIn.push(im);}
    }
    if(PHASE!=='scanning')_topReplay(0);
    if(PHASE!=='scanning'||_wallQ.length>40)delay=Math.min(delay,45);
    if(!_wallPump&&!off())_wallPump=setTimeout(step,delay);
  },wait);
}
if(typeof D!=='undefined'&&D.addEventListener)D.addEventListener('visibilitychange',()=>{if(!D.hidden)pumpWall();});
function seedWallFromCSE(){
  if(PHASE!=='scanning'&&!REPLAY)return;
  ((_lastAssets&&_lastAssets.gimages)||[]).forEach(m=>{if(m&&m.src)pushWall({domain:nw(m.host),url:m.host?'https://'+m.host:'',imgsrc:m.src,kind:'image'});});
  pumpWall();
}

/* ── REPLAY on report-open ──────────────────────────────────────────────────
   A finished /s/<slug> report has no live SSE image stream, so the "Leaks coming in" wall and the
   generated per-domain screenshot panels would sit empty — only the CSE thumbnails ever rendered,
   which is why an opened report showed far fewer images than watching a live scan. Rebuild the image
   pool from the report's OWN data (every per-domain leak image URL + the CSE Google-Images thumbs +
   the vetted gallery) and stream it back through the normal wall pipeline, so opening a report shows
   the leaks flooding in ("brrr") AND fills every generated panel exactly like a live run. */
let _replayMedia=null,_replayKey='',_replayFetching=false,_replayed='',_wallSeeded='';
function ensureReplayMedia(){
  if(!_canRep())return;
  const k=JOB||PREFIX||'x',g=_sGen;if(_replayKey===k||_replayFetching||!(_lastRep&&_lastRep.total>0))return;
  _replayFetching=1;
  fetch(api('/api/replay-media')).then(r=>{if(!r.ok)throw 0;return r.json();})
    .then(j=>{if(_sGen!==g)return;_replayFetching=0;_replayMedia=Array.isArray(j&&j.images)?j.images:null;_replayKey=k;maybeReplay();})
    .catch(()=>{if(_sGen!==g)return;_replayFetching=0;_replayMedia=null;_replayKey=k;maybeReplay();});
}
function _relTiles(seen){
  const out=[];
  ((_lastAssets&&_lastAssets.gimages)||[]).forEach(m=>{if(m&&m.src&&!seen.has(m.src)){seen.add(m.src);out.push({domain:nw(m.host),url:m.host?'https://'+m.host:'',imgsrc:m.src,kind:'image'});}});
  ((_lastAssets&&_lastAssets.gallery)||[]).forEach(g=>{const s=g.src?asset(g.src,520):'';if(s&&!seen.has(s)){seen.add(s);out.push({domain:nw(g.domain),url:g.domain?'https://'+g.domain:'',imgsrc:s,kind:'image'});}});
  return out;
}
function replayPool(){
  const seen=new Set(),rel=_relTiles(seen),out=rel.filter(x=>x.imgsrc.startsWith('data:')),gal=rel.filter(x=>!x.imgsrc.startsWith('data:'));
  if(Array.isArray(_replayMedia)){
    _replayMedia.forEach(it=>{const d=it&&it[0],u=it&&it[1];if(u&&!seen.has(u)){seen.add(u);out.push({domain:nw(d),url:u,kind:'image'});}});
  }else{
    Object.keys(_byDom||{}).forEach(d=>{(_byDom[d]||[]).forEach(r=>{
      if(r&&r.url&&!seen.has(r.url)&&(r.kind==='image'||/\.(jpe?g|png|webp|gif|avif)(\?|$)/i.test(r.url))){seen.add(r.url);out.push({domain:nw(d),url:r.url,kind:'image'});}});});
  }
  return out.concat(gal);
}
function maybeReplay(){
  if(!_canRep()||!_assetsReady)return;
  const k=JOB||PREFIX||'x';if(_replayed===k)return;
  const w=$('livewall'),sub=$('wallsub');
  if(_wallSeeded!==k){
    const rel=_relTiles(new Set());
    if(rel.length&&w){
      _wallSeeded=k;REPLAY=true;D.body.classList.add('replaying');if(sub)sub.textContent='— replaying this scan';
      const frag=D.createDocumentFragment();let n=0;
      for(const ev of rel){
        if(n>=WALL_MAX)break;const dk='cse:'+ev.imgsrc;if(wallSeen.has(dk))continue;wallSeen.add(dk);
        const im=ce('img');im.decoding='async';_setBlur(im,ev.imgsrc);
        const tl=buildWallTile(ev,im);if(_tileIO)_tileIO.observe(tl);frag.appendChild(tl);
        feedSiteShot({src:ev.imgsrc,host:ev.domain||'',page:ev.url||''});n++;
      }
      if(frag.childNodes.length)w.appendChild(frag);trimWall();wallCount();
    }
  }
  if(_replayKey!==k){ensureReplayMedia();return;}
  const pool=replayPool();if(!pool.length)return;
  _replayed=k;REPLAY=true;D.body.classList.add('replaying');if(sub)sub.textContent='— replaying this scan';
  if(w&&!w.querySelector('.wtile')&&!w.querySelector('.wallempty')){const d=ce('div');d.className='wallempty';d.textContent='◗ replaying — the leaks this scan found, streaming back in…';w.appendChild(d);}
  _replayRest=pool.splice(REPLAY_MEDIA_CAP+80);pool.forEach(pushWall);pumpWall();
}

let lastPulse=0;
function renderChips(rep){
  const el=$('chips');if(!el)return;const al=(rep&&rep.aliases)||[],k=al.join('|');
  if(el.childElementCount===al.length&&el.dataset.k===k)return;
  el.innerHTML='';el.dataset.k=k;al.forEach(a=>{const c=ce('span');c.className='chip2';c.textContent=a;el.appendChild(c);});
}
let _domSig={};
function applyReport(rep,byDomain){
  if(rep&&rep.phase==='scanning')_wasScan=true;
  const pp=_lastRep?_lastRep.phase:'',pc=Boolean(pp&&pp!==rep.phase),sg={};
  _lastRep=rep;
  renderChips(rep);
  domCount={};rep.domains.forEach(d=>{domCount[d.domain]=d.n;sg[d.domain]=d.n+'/'+d.s;});
  repPages=rep.pages||0;
  Object.keys(_byDom).forEach(k=>{if(domCount[k]==null)delete _byDom[k];});
  if(byDomain)Object.keys(byDomain).forEach(k=>{if(domCount[k]==null)return;const inc=byDomain[k]||[],cur=_byDom[k];
    if(!cur||pc||inc.length>=cur.length||inc.length>=domCount[k]||cur.length>domCount[k])_byDom[k]=inc;});
  const wg=$('groups');
  if(wg)[...wg.children].forEach(c=>{const dm=c.getAttribute&&c.getAttribute('data-dom');
    if(dm&&c.dataset&&(pc||_domSig[dm]!==sg[dm])){c.dataset.loaded='';c._inv=true;}});
  _domSig=sg;
  _doms=rep.domains;
  const inst=rep.phase!=='scanning'&&!odo.s_total,nd=rep.domains.length,q=rep.quote||0,mo=rep.monthly||0,md=rep.direct_media||0,pg=Math.max(0,(rep.total||0)-md),sc=rep.phase==='scanning';
  [['h_leaks',rep.total],['h_sites',nd],['s_total',rep.total],['s_likely',rep.likely],['s_sites',nd],['s_dm',md]].forEach(([k,v])=>setNum(k,v,inst));
  _tx($('s_quote'),'€'+fmt(q));
  _stW($('band_price'),Math.max(3,Math.min(100,Math.round(100*(q-250)/250)))+'%');
  _tx($('s_monthly'),mo?('one-time · + €'+fmt(mo)+'/mo optional ongoing protection'):'one-time · optional ongoing protection');
  _tx($('s_sites_s'),nd+' domains');
  _stW($('band_total'),(rep.total?Math.round(md/rep.total*100):0)+'%');
  _tx($('band_totaltx'),fmt(md)+' media · '+fmt(pg)+' pages');
  _tx($('linkpill'),fmt(rep.total)+' links');_tx($('dompill'),nd+' domains');
  _tx($('linkcount'),rep.total?('— '+fmt(rep.total)):'');
  _tx($('subline'),rep.total?"Real-time map of everywhere this creator's content has been reposted — grouped links, screenshots, and Google hits.":(sc?"Scanning… results are filling in live below.":"No scan yet — enter a handle below and hit Start."));
  const fe=$('feed');if(fe&&fe.hidden!==!sc)fe.hidden=!sc;
  renderBars(rep.domains);
  if(byDomain){renderGroups(_byDom,rep.domains);renderTop(_byDom,rep.domains);}
  if(rep.mega&&rep.mega.length)_need('actions',()=>renderMega((_lastRep||{}).mega),1);
  else{const s=$('megasec');if(s&&!s.hidden)s.hidden=true;}
  if(typeof renderLiveSiteTiles==='function')renderLiveSiteTiles();
  _wGD=true;_schedCommit();
  if(typeof checkMile==='function')checkMile(rep.total);
  if(rep.total>lastPulse){lastPulse=rep.total;if(!D.hidden&&_inV.stats){const st=$('s_total').closest('.stat');if(st){st.classList.remove('pulse');_pPulse=st;_schedCommit();}}}
  maybeShowCardPopup(rep);
}
function setStatus(s){
  const sc=Boolean(s.scan&&s.scan.running),tot=(s.report&&s.report.total)||0;
  if(sc){_wasScan=true;if(es&&es.readyState===1)_esDrop=false;}else if(tot>0&&_esDrop)setTimeout(ensureReplayMedia,0);
  setPhase(sc?'scanning':(tot>0?'done':'idle'));
  if(s.scan){lastScan.running=sc;lastScan.handle=s.scan.handle||lastScan.handle;lastScan.status=s.scan.status||'';
    if(typeof renderCmd==='function')renderCmd(s.scan);
    if(Array.isArray(s.scan.prog)&&s.scan.prog[1]>0)lastScan.progress=s.scan.prog[0]+' of '+s.scan.prog[1]+' known leak sites crawled';}
  if(typeof _updProg==='function')_updProg(s,sc);else{const pw=$('progwrap');if(pw&&!pw.hidden)pw.hidden=true;}
  refreshAssetsIfGrew(s.asset_counts);
  _tx($('statusbadge'),'● '+(s.status||s.mode));
  const lv=$('live');if(lv&&lv.classList.contains('scanning')!==sc)lv.classList.toggle('scanning',sc);
  _tx($('livetx'),sc?'⟳ SCANNING':(s.mode==='report'?'LIVE REPORT':(s.done?'DONE':'LIVE')));
  _tx($('foot'),`source: ${s.source||'—'} · mode: ${s.mode} · ${(s.asset_counts?s.asset_counts.gallery:0)} screenshots · ${(s.asset_counts?s.asset_counts.cse:0)} CSE · seq ${fmt(s.seq)}`);
}
/*@end:report*/

/*@split:actions*/
function renderDM(dm){
  const row=$('dmrow');if(!row)return;row.innerHTML='';
  [['instagram','ig','Instagram','📸'],['whatsapp','wa','WhatsApp','💬'],['telegram','tg','Telegram','✈']]
    .forEach(([k,cls,lb,ic])=>{if(dm[k]){const a=ce('a');a.className='dm '+cls;a.href=dm[k];a.target='_blank';a.rel='noopener';a.textContent=ic+' '+lb;row.appendChild(a)}});
}
function renderMega(packs){
  packs=packs||[];
  const sz=n=>n>=1e9?(n/1e9).toFixed(1)+' GB':n?Math.max(1,Math.round(n/1e6))+' MB':'';
  const html=packs.map(p=>`<li><a href="${esc(p.url)}" ${_BL}>${esc(p.title)}</a><span>${[sz(p.size),p.videos&&fmt(p.videos)+' videos',p.images&&fmt(p.images)+' images',p.posted,p.site].filter(Boolean).map(esc).join(' · ')}</span></li>`).join('');
  const sig=packs.length+'|'+html;
  if(sig===_megaSig)return;_megaSig=sig;
  const sec=$('megasec'),h=!packs.length;if(sec&&sec.hidden!==h)sec.hidden=h;
  _tx($('megapill'),fmt(packs.length)+(packs.length===1?' folder':' folders'));
  const ul=$('megalist');if(ul&&ul._html!==html){ul._html=html;ul.innerHTML=html;}
}
function renderGoogleAlso(rep){
  const box=$('galsosec');if(!box||!rep)return;
  const sites=rep.cse_sites||[],top=rep.top_leaks||[];
  if(!sites.length&&!top.length){if(!box.hidden)box.hidden=true;return;}
  const sig=(rep.google_total||0)+'|'+sites.map(s=>s.domain+':'+(s.occ||0)+':'+(s.url||'')).join(',')+'|'+top.join(',');
  if(sig===_galsoSig)return;_galsoSig=sig;
  const tot=rep.google_total?'~'+fmt(rep.google_total):'';
  $('galead').innerHTML=tot?'Google is indexing <b>'+tot+' results</b> for your name across <b>'+sites.length+'+ sites</b> — the public pages anyone finds just by searching. We get them delisted from Google too.':'Public pages indexing your name across <b>'+sites.length+'+ sites</b>.';
  $('gsites').innerHTML=sites.map(s=>`<div class=grow><a class=gdom href="${esc(s.url||'https://'+s.domain)}" ${_BL}>${esc(s.domain)}</a><span class=gurls>${fmt(s.occ||1)}+ URLs</span></div>`).join('')||'<span class=mut>—</span>';
  $('gtop').innerHTML=top.map(u=>`<li><a href="${esc(u)}" ${_BL}>${esc(u)}</a></li>`).join('')||'<li class=mut>—</li>';
  if(box.hidden)box.hidden=false;
}
function _makeLinkLi(l){const li=ce('li'),a=ce('a');li.dataset.u=l.url;a.href=l.url;a.target='_blank';a.rel='noopener';a.textContent=shortUrl(l.url);li.appendChild(a);return li;}
function renderDomainLinks(ul,links){
  const list=(links||[]).slice(0,800);ul.querySelectorAll('li[data-status]').forEach(n=>n.remove());
  if(!list.length){ul.innerHTML='<li class=mut data-status>…</li>';return;}
  const ex=new Map();[...ul.children].forEach(li=>{const u=li.dataset.u||(li.querySelector('a')&&li.querySelector('a').getAttribute('href'));if(u)ex.set(u,li);else li.remove();});
  const want=new Set(list.map(l=>l.url));ex.forEach((li,u)=>{if(!want.has(u))li.remove();});
  const frag=D.createDocumentFragment(),seen=new Set(ex.keys());
  list.forEach(l=>{if(l&&l.url&&!seen.has(l.url)){seen.add(l.url);frag.appendChild(_makeLinkLi(l));}});
  if(frag.childNodes.length)ul.appendChild(frag);
}
function loadDomainLinks(det){
  const dom=det.getAttribute('data-dom'),ul=det.querySelector('[data-ul]');if(!dom||!ul)return;
  const want=+(det.dataset.want||0),ws=String(want);
  if(det.dataset.loaded===ws&&ul.querySelector('a'))return;
  const prev=_byDom[dom]||[];
  if(prev.length>=want&&prev.length){det.dataset.loaded=ws;renderDomainLinks(ul,prev);return;}
  if(det._fetching){det._dirty=1;return;}
  clearTimeout(det._retryT);det._retryT=null;
  if(!ul.querySelector('a'))ul.innerHTML='<li class=mut data-status>loading…</li>';
  det._fetching=1;det._dirty=det._inv=0;const g=_sGen;
  fetch(api('/api/domain-links',{d:dom})).then(r=>{if(!r.ok)throw 0;return r.json();}).then(j=>{
    if(_sGen!==g)return;
    if(!j||!Array.isArray(j.links))throw 0;
    det._fetching=0;det._retryN=0;clearTimeout(det._retryT);det._retryT=null;
    det.dataset.loaded=det._inv?'':ws;renderDomainLinks(ul,j.links);
    if(det._dirty){det._dirty=0;if(det.open&&det.dataset.loaded!==det.dataset.want)loadDomainLinks(det);}
  }).catch(()=>{
    det._fetching=0;if(_sGen!==g)return;
    if(!ul.querySelector('a')&&prev.length)renderDomainLinks(ul,prev);
    ul.querySelectorAll('li[data-status]').forEach(n=>n.remove());
    const li=ce('li');li.className='mut';li.setAttribute('data-status','err');li.textContent="couldn't load all, retrying";ul.appendChild(li);
    clearTimeout(det._retryT);const n=(det._retryN||0)+1;det._retryN=n;
    if(det.open&&n<=5)det._retryT=setTimeout(()=>{det._retryT=null;if(det.open)loadDomainLinks(det);},Math.min(1000*n,4000));
    else if(det._dirty)det._dirty=0;
  });
}
function _flushExp(){
  const ex=_pExp;_pExp=null;const b=$('exportload');
  if(ex.t!=null){$('exportbox').value=ex.t;const n=ex.t.split('\n').filter(x=>x&&!x.startsWith('#')).length;_tx($('exportpill'),fmt(n)+' links');}
  if(b){b.disabled=Boolean(ex.busy);_tx(b,ex.busy?'loading…':'⟳ Load full list');}
}
async function copyLinks(bucket){
  try{const r=await fetch(api('/api/links',bucket?{bucket}:null));const t=await r.text();
    await navigator.clipboard.writeText(t);toast('Copied '+t.split('\n').filter(Boolean).length.toLocaleString()+' links');return t;
  }catch(e){toast('Copy blocked — use Download .txt');return ''}
}
async function sendMailLinks(){
  const to=$('mailto').value.trim();
  if(!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(to)){$('mailmsg').textContent='enter a valid email';return}
  $('mailmsg').textContent='sending…';$('mailbtn').disabled=true;
  try{
    const r=await fetch(api('/api/mail'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:to,bucket:'LIKELY'})});
    const j=await r.json();
    if(j.ok){$('mailmsg').textContent='✓ sent to '+to;toast('Links emailed to '+to)}
    else{$('mailmsg').textContent='✗ '+(j.error||'failed')}
  }catch(e){$('mailmsg').textContent='✗ failed'}
  $('mailbtn').disabled=false;
}
async function loadExport(){const g=_sGen;_pExp={busy:true};_schedCommit();let t='';
  try{t=await (await fetch(api('/api/links'))).text();if(_sGen!==g)return '';_pExp={busy:false,t};_schedCommit();}
  catch(e){if(_sGen!==g)return '';_pExp={busy:false};_schedCommit();toast('Load failed');}
  return t;}
async function copyExportLinks(){let t=$('exportbox').value;if(!t)t=await loadExport();
  if(t){try{await navigator.clipboard.writeText(t);toast('Copied the full collected-links list');}
    catch(e){toast('Copy blocked — use Download');}}}
/*@end:actions*/

/*@split:chat*/
function addMsg(logEl,cls,txt){const d=document.createElement('div');d.className='msg '+cls;d.textContent=txt;logEl.appendChild(d);logEl.scrollTop=logEl.scrollHeight;return d}
function chatContext(){
  const tops=Object.entries(domCount).sort((a,b)=>b[1]-a[1]).slice(0,10).map(([d,n])=>`${d} (${fmt(n)})`).join(', ');
  const who=lastScan.handle||PREFIX||'this creator';
  const ex=(_doms||[]).slice(0,6).map(d=>{
    const ls=(_byDom[d.domain]||[]).filter(l=>l&&l.url),picks=[];
    const pg=ls.find(l=>l.kind==='page');if(pg)picks.push(pg);
    const md=ls.find(l=>l.kind!=='page');if(md)picks.push(md);
    for(const l of ls){if(picks.length>=3)break;if(!picks.includes(l))picks.push(l);}
    const parts=picks.map(l=>`[${l.kind||'link'}] ${l.url}`);
    return parts.length?`${d.domain}: ${parts.join(' | ')}`:'';
  }).filter(Boolean).join('\n');
  const exBlock=ex?`\nexample found URLs (this visitor's OWN leaks — the same links the on-page list already `+
    `shows; each is tagged [page] = the webpage hosting the leak, [image]/[video] = a direct media file. `+
    `You MAY quote one or two verbatim when they ask to see a leak — give a [page] link when they ask for `+
    `the page, a media link when they ask for the image; never the whole list, never invent one):\n${ex}`:'';
  const nums=`${fmt(odo.s_total||0)} detected leak links, ${fmt(odo.s_likely||0)} DMCA-ready (high-confidence), `+
    `across ${odo.h_sites||0} sites, ${fmt(odo.s_dm||0)} direct media URLs, ${fmt(repPages||0)} pages`;
  if(lastScan.running)
    return `A deep scan is CURRENTLY RUNNING and NOT finished for @${who}. Progress: `+
      `${lastScan.progress||'crawling known leak sites'}; current pipeline step: ${lastScan.status||'running'}. `+
      `The numbers are still climbing and will keep growing until it completes. So far: ${nums}. `+
      `Top sites so far: ${tops||'…'}.${exBlock}\nIMPORTANT: tell the user the scan is STILL IN PROGRESS — do NOT `+
      `say it is complete/final and do NOT present these counts as final totals; they are a live running tally.`;
  return `Scan for @${who} is COMPLETE. Totals: ${nums}. Top sites by file count: ${tops||'…'}.${exBlock}`;
}
let chatBusy=false,_chatWired=false;
async function sendChatInto(text,logEl,inputEl){
  if(chatBusy||!text.trim())return;chatBusy=true;
  addMsg(logEl,'me',text);if(inputEl)inputEl.value='';const bot=addMsg(logEl,'bot','…');
  try{
    const r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({messages:[{role:'user',content:text}],scan_context:chatContext()})});
    const rd=r.body.getReader(),dec=new TextDecoder();let buf='',out='';
    while(true){const {value,done}=await rd.read();if(done)break;buf+=dec.decode(value,{stream:true});
      let i;while((i=buf.indexOf('\n\n'))>=0){const fr=buf.slice(0,i);buf=buf.slice(i+2);let ev='message',data='';
        fr.split('\n').forEach(l=>{if(l.startsWith('event:'))ev=l.slice(6).trim();else if(l.startsWith('data:'))data+=l.slice(5).trim()});
        if(ev==='token'){try{out+=JSON.parse(data)}catch(e){}bot.textContent=out;logEl.scrollTop=1e9}}
    }
    if(!out)bot.textContent='(no response)';
  }catch(e){bot.textContent='Chat is unavailable right now.'}
  chatBusy=false;
}
const sendChat=text=>sendChatInto(text,$('clog'),$('cin'));
function initChat(){
  if(!_chatWired){
    _chatWired=true;
    $('csend').onclick=()=>sendChat($('cin').value);
    $('cin').addEventListener('keydown',e=>{if(e.key==='Enter')sendChat($('cin').value)});
    $('askform').addEventListener('submit',e=>{e.preventDefault();const v=$('askinput').value;if(!v.trim())return;
      $('askans').classList.add('on');sendChatInto(v,$('askans'),$('askinput'));});
  }
  if($('clog').children.length)return;
  addMsg($('clog'),'bot',"Hi — I can explain what this scan found and how to get the leaks removed. Ask me anything.");
  ['Is this all of them?','Which sites?','How to remove them?','Will they come back?',"What's the cost?"]
    .forEach(q=>{const b=document.createElement('b');b.textContent=q;b.onclick=()=>sendChat(q);$('qr').appendChild(b)});
}
/*@end:chat*/

/*@split:scan*/
let _progSig='';
function _updProg(s,scanning){
  const pw=$('progwrap'),ps=$('progsteps'),pt=$('progtx');if(!pw||!ps)return;
  const STEPS8=[
    {label:'Presence scan',ids:['scan']},
    {label:'Google & CSE',ids:['cse','gshots','gcapture','images']},
    {label:'Seed frontier',ids:['seed','seedurl']},
    {label:'Deep crawl',ids:['crawl']},
    {label:'Clean & dedupe',ids:['clean']},
    {label:'Triage',ids:['triage']},
    {label:'Gallery',ids:['gallery']},
    {label:'Export & report',ids:['export','report']}];
  if(!ps.childElementCount){
    STEPS8.forEach((s2,i)=>{const seg=document.createElement('div');seg.className='seg';
      seg.title=(i+1)+' · '+s2.label;seg.innerHTML='<span class=fill></span>';ps.appendChild(seg);});
  }
  const segs=ps.children;
  if(scanning){
    const ls2=(s.scan&&s.scan.lines)||[],idx={};
    STEPS8.forEach((s2,i)=>s2.ids.forEach(id=>{idx[id]=i;}));
    let ci=(s.scan&&typeof s.scan.step_idx==='number')?s.scan.step_idx:-1;
    if(ci<0){for(const ln of ls2){const m=String(ln).match(/\[([a-z]+)\]/);if(m&&idx[m[1]]!=null&&idx[m[1]]>ci)ci=idx[m[1]];}}
    if(ci<0)ci=0;
    let cur=0,tot=0;
    if(s.scan&&Array.isArray(s.scan.prog)&&s.scan.prog.length===2){cur=+s.scan.prog[0]||0;tot=+s.scan.prog[1]||0;}
    else{for(let i=ls2.length-1;i>=0;i--){const m=String(ls2[i]).match(/\[(\d+)\s*\/\s*(\d+)\]/);if(m){cur=+m[1];tot=+m[2];break;}}}
    const isCrawl=ci===3&&tot>0,frac=isCrawl?Math.min(1,cur/tot):0,pct=isCrawl?Math.round(frac*100):-1;
    const psig='1|'+ci+'|'+cur+'|'+tot;
    if(psig===_progSig&&!pw.hidden)return;_progSig=psig;
    if(pw.hidden)pw.hidden=false;
    for(let i=0;i<segs.length;i++){
      const seg=segs[i],fill=seg.querySelector('.fill');
      seg.classList.toggle('done',i<ci);seg.classList.toggle('active',i===ci);
      if(i<ci){seg.classList.remove('indet');_stW(fill,'');}
      else if(i===ci){if(isCrawl){seg.classList.remove('indet');_stW(fill,pct+'%');}else{seg.classList.add('indet');_stW(fill,'');}}
      else{seg.classList.remove('indet');_stW(fill,'0');}
    }
    _tx(pt,(ci+1)+'/8 · '+STEPS8[ci].label+(isCrawl?' · '+cur+' / '+tot+' sites':''));
  }else{
    if(_progSig==='0'&&pw.hidden)return;_progSig='0';
    if(!pw.hidden)pw.hidden=true;
    for(let i=0;i<segs.length;i++){if(segs[i].className!=='seg')segs[i].className='seg';_stW(segs[i].querySelector('.fill'),'0');}
  }
}
function renderCmd(scan){if(!scan||!scan.cmd)return;const pre=$('scancmdpre');
  _tx(pre,scan.cmd);const box=$('scancmd');if(box&&box.hidden)box.hidden=false;}
$('cmdcopy').onclick=()=>{const t=$('scancmdpre').textContent;if(!t)return;
  navigator.clipboard.writeText(t).then(()=>toast('Command copied — paste it to reproduce the run'))
    .catch(()=>toast('Select the command to copy'));};
const LOG_CAP=800;let _logN=0;
// a reader who scrolled back keeps the text in place: trim once they are at the newest line again, or when lines were skipped (all)
function _trimLog(log,all){
  if(_logN<=LOG_CAP||!all&&log.scrollTop<-4&&_logN<8000)return;
  const fc=log.firstChild,useFc=fc&&fc.nodeType===3,s=useFc?fc.data:(log.textContent||'');
  let drop=_logN-LOG_CAP,i=0;
  while(drop>0&&i>=0){i=s.indexOf('\n',i);if(i<0)break;i++;drop--;}
  if(i>0){
    if(useFc){if(typeof fc.deleteData==='function')fc.deleteData(0,i);else fc.data=s.slice(i);}
    else log.textContent=s.slice(i);
    _logN=LOG_CAP;
  }
}
function _flushLog(){
  const log=$('scanlog');
  if(!log){_pLogR=null;_pLog.length=0;return;}
  if(_pLogR!==null){
    let ls=_pLogR.split('\n');if(ls.length&&!ls[ls.length-1])ls.pop();
    if(ls.length>LOG_CAP)ls=ls.slice(-LOG_CAP);
    const txt=ls.length?ls.join('\n')+'\n':'';
    if(typeof D.createTextNode==='function'){log.textContent='';if(txt)log.appendChild(D.createTextNode(txt));}
    else log.textContent=txt;
    _logN=ls.length;_pLogR=null;
  }
  if(_pLog.length){
    if(_pLog.length>LOG_CAP)_pLog.splice(0,_pLog.length-LOG_CAP);
    const chunk=_pLog.join('\n')+'\n';_pLog.length=0;
    let add=0;for(let k=chunk.indexOf('\n');k>=0;k=chunk.indexOf('\n',k+1))add++;
    const fc=log.firstChild;
    if(fc&&fc.nodeType===3){if(typeof fc.appendData==='function')fc.appendData(chunk);else fc.data+=chunk;}
    else if(typeof D.createTextNode==='function')log.appendChild(D.createTextNode(chunk));
    else log.textContent+=chunk;
    _logN+=add;_trimLog(log,add>=LOG_CAP);
  }
}
function _wireCancel(){const cx=$('scancancel');if(cx){cx.textContent='■ Cancel';cx.disabled=false;cx.onclick=()=>{cx.textContent='stopping…';fetch(api('/api/scan/cancel'),{method:'POST'});};}}
_wireCancel();
function openScan(){document.body.classList.add('scanopen');$('scanpanel').scrollIntoView({behavior:'smooth',block:'center'});setTimeout(()=>$('scanhandle').focus(),250)}
function resetReportTiles(){
  ++_sGen;_lastSeq=-1;_stopPoll();if(_scanAC){_scanAC.abort();_scanAC=new AbortController();}_wallIn.forEach(im=>{if(!im.complete)im.src='';});_wallIn=[];
  _scanTimers.forEach(clearTimeout);_scanTimers.length=0;
  wallSeen.clear();_wallQ.length=0;if(_wallPump){clearTimeout(_wallPump);_wallPump=null;}if(_tileIO)_tileIO.disconnect();if(_panIO)_panIO.disconnect();_imgC.forEach(v=>_revU(v.o));_imgC.clear();$('livewall').innerHTML='';
  if(_ssTimer){clearTimeout(_ssTimer);_ssTimer=null;}
  if(_frOn&&_frRaf&&typeof cancelAnimationFrame==='function'){cancelAnimationFrame(_frRaf);_frRaf=0;_frOn=false;}
  for(const k in _odoA)delete _odoA[k];for(const k in odo)delete odo[k];
  for(const k in _liveTiles)delete _liveTiles[k];_realShotDoms.clear();domCount={};_domSig={};_lastRep=null;_lastAssets=null;lastPulse=0;_wasScan=false;_esDrop=false;_cardPopped=false;
  REPLAY=false;if(D.body&&D.body.classList)D.body.classList.remove('replaying');if($('wallsub'))$('wallsub').textContent='— live';
  if(typeof mileIdx!=='undefined')mileIdx=0;
  _grpMap.forEach(r=>{if(r&&r.det&&r.det._retryT){clearTimeout(r.det._retryT);r.det._retryT=null;}});
  _barMap.clear();_grpMap.clear();_topMap.clear();_barsSig='';_grpSig='';_topSig='';_galsoSig='';_megaSig='';_progSig='';_wallCnt=-1;
  _pSt=null;_pAst=null;_pEnd=null;_pTst=null;_pExp={busy:false};_pFeed.length=0;_pWall.length=0;_pShot.length=0;_pLog.length=0;_pLogR=null;_pScM=null;_wSS=false;_wGD=false;_pPulse=null;_pMile=null;_gdeepRows=null;_gdeepNext=0;_gdeepNP=0;_gdeepH='';_gdeepRep=null;
  renderedShots.clear();_assetSig='';_gdeepSig='';_gdeepGen++;_byDom={};_donePolls=0;_replayMedia=null;_replayKey='';_replayFetching=false;_replayed='';_wallSeeded='';_wallSlot=0;_wallAt=0;_replayDone=[];_replayNext=0;_replayRest=[];_assetsReady=false;if(_ssChunkTimer){clearTimeout(_ssChunkTimer);_ssChunkTimer=null;}
  _revU(_cardUrl);_cardUrl='';
  if($('cardpop')&&$('cardpop').classList)$('cardpop').classList.remove('show');
  if($('cardimg')){if($('cardimg').removeAttribute)$('cardimg').removeAttribute('src');else $('cardimg').src='';}
  if($('carddl')){if($('carddl').removeAttribute)$('carddl').removeAttribute('href');else $('carddl').href='';}
  ['shotgrid','groups','bars','toplist','feed','gstrip','gsites','gtop'].forEach(id=>{const e=$(id);if(e)e.innerHTML='';});
  if($('toppill'))$('toppill').textContent='most-linked';
  const ch=$('chips');if(ch){ch.innerHTML='';if(ch.dataset)ch.dataset.k='';}
  const ml=$('megalist');if(ml){ml.innerHTML='';ml._html='';}
  ['gsearchsec','galsosec','megasec'].forEach(id=>{const e=$(id);if(e)e.hidden=true;});
  $('siteshotgrids').innerHTML='';$('siteshotgrids').hidden=true;_ssPool.length=0;_ssSeen.clear();for(const k in _ssHC)delete _ssHC[k];_logN=0;
  $('herofaces').innerHTML='';_heroSeen.clear();
  $('shotpill').textContent='0 captured';$('exportbox').value='';$('exportpill').textContent='0 links';$('wallcount').textContent='0 shown';$('mailmsg').textContent='';
  _wireCancel();
}
function maybeAutoSaveCard(done){_flushNow();   // hidden tab: the final numbers still wait for a frame
  const k=JOB||'x';if(_cardAutoSaved===k||!((odo.s_total>0)||(_lastRep&&_lastRep.total>0)))return;_cardAutoSaved=k;buildCard({done:done===true});}
function streamScan(){
  if(streamScan._es){try{streamScan._es.close()}catch(e){}}
  const se=new EventSource(api('/api/scan/stream'));streamScan._es=se;const log=$('scanlog');
  se.addEventListener('snapshot',e=>{const s=JSON.parse(e.data);if(s.lines&&s.lines.length){_pLog.length=0;_pLogR=s.lines.join('\n')+'\n';}_pScM=s;_schedCommit();});
  se.addEventListener('lines',e=>{const d=JSON.parse(e.data);if(d.lines&&d.lines.length){_pLog.push(...d.lines);if(_pLog.length>LOG_CAP)_pLog.splice(0,_pLog.length-LOG_CAP);}if(d.scan)_pScM=d.scan;_schedCommit();});
  se.addEventListener('end',e=>{const s=JSON.parse(e.data);_pScM=s;_pEnd=s;lastScan.running=false;se.close();
    D.body.classList.add('scandone');   // now, not in the frame: 'done' state in the same frame must not start the replay
    _schedCommit();
    _need('actions',()=>loadExport(),1);
    if(s.rc===0)_scanT(()=>_need('card',()=>maybeAutoSaveCard(true),1),900);
  });
}
/*@end:scan*/

function initFeatures(s){
  if(featInit)return;featInit=true;
  DM=s.dm||{};PREFIX=s.prefix||PREFIX;if(Object.values(DM).some(Boolean))_need('actions',()=>renderDM(DM),1);
  if(JOB)showShare();
  if(s.scan_enabled){
    $('newscanbtn').hidden=false;
    const empty=!(s.report&&s.report.total),running=s.scan&&s.scan.running;
    if(empty&&!running&&!JOB)setTimeout(()=>$('scanhandle').focus(),300);
  }
  if(s.chat_enabled)_auto('chat',()=>{$('chatsec').hidden=false;$('askbar').hidden=false;initChat();});
  if(s.scan&&s.scan.running)_auto('scan',()=>streamScan());
}
function onSnapshot(e){
  const fromInit=Boolean(e&&e._snap);
  const s=fromInit?e._snap:JSON.parse(e.data);
  initFeatures(s);
  if(typeof applyReport!=='function'){
    if((s.report&&s.report.total>0)||(s.scan&&s.scan.running)){_auto('report',()=>onSnapshot({_snap:s}));return;}
    setPhase('idle');$('statusbadge').textContent='● '+(s.status||s.mode);
    $('subline').textContent="No scan yet — enter a handle below and hit Start.";
    $('livetx').textContent=s.mode==='report'?'LIVE REPORT':'LIVE';
    $('foot').textContent=`source: ${s.source||'—'} · mode: ${s.mode} · 0 screenshots · 0 CSE · seq ${fmt(s.seq)}`;
    _maybeStopPoll();
    return;
  }
  renderChips(s.report);
  if(typeof MILES!=='undefined'){mileIdx=0;while(mileIdx<MILES.length&&s.report.total>=MILES[mileIdx])mileIdx++;}
  if(s.assets||s.assets_streamed)_assetSig=assetSig(s.asset_counts);
  _lastSeq=s.seq!=null?s.seq:-1;
  _pSt=null;   // older than this snapshot
  applyReport(s.report,s.by_domain);setStatus(s);_maybeStopPoll();
  if(PHASE==='idle'&&U&&U.sessions)_idleForm();
  if(s.assets){_pAst=s.assets;_schedCommit();}
  if(_canRep())
    requestAnimationFrame(()=>setTimeout(ensureReplayMedia,0));
  if(s.report&&s.report.phase==='scanning'){
    const seed=(s.recent||[]).slice(-40);
    seed.forEach((ev,i)=>_scanT(()=>{if(typeof pushFeed==='function')pushFeed(ev,true);pushWall(ev);},i*120));
  }
}
function onAssets(e){
  const a=JSON.parse(e.data);
  _assetsReady=true;
  if(typeof applyAssets!=='function')return;
  if(a&&Object.keys(a).length){_pAst=a;_schedCommit();}
  else maybeReplay();
}
function onBatch(e){
  const {events,state}=JSON.parse(e.data);
  if(typeof applyReport!=='function')return;
  if(state){if(state.seq!=null&&state.seq>_lastSeq)_lastSeq=state.seq;_pSt=state;}
  if(events&&events.length){
    for(let i=0;i<events.length;i++){
      const ev=events[i];
      if(typeof pushFeed==='function')pushFeed(ev);
      pushWall(ev);
    }
  }
  _schedCommit();
}
function _stopPoll(){if(_pollId){clearInterval(_pollId);_pollId=0;}}
function _armPoll(){if(!_pollId)_pollId=setInterval(_pollTick,5000);}
function _maybeStopPoll(){
  if(!es||es.readyState!==1||lastScan.running)return;
  if((!JOB&&PHASE==='idle')||(PHASE==='done'&&_lastRep&&_lastRep.phase==='done'&&(!_wasScan||_donePolls>=2)))_stopPoll();
}
function _pollTick(){
  if(D.hidden&&PHASE==='done'&&!lastScan.running)return;
  if(!JOB&&PHASE==='idle'&&!lastScan.running&&es&&es.readyState===1){_stopPoll();return;}
  const settled=PHASE==='done'&&!lastScan.running&&_lastRep&&_lastRep.phase==='done'&&es&&es.readyState===1;
  if(settled){if(!_wasScan||_donePolls>=2){_stopPoll();return;}_donePolls++;}else{_donePolls=0;}
  const g=_sGen;
  if(typeof applyReport==='function')fetch(api('/api/state',{slim:'1'})).then(r=>r.json()).then(s=>{if(_sGen!==g||(_isSD()&&s.scan&&s.scan.running)||(s.seq!=null&&s.seq<_lastSeq))return;if(s.seq!=null)_lastSeq=s.seq;_pSt=null;applyReport(s.report,s.by_domain);setStatus(s);_maybeStopPoll();}).catch(()=>{});
}
function openStream(skipSeq,skipVer){
  if(es){try{es.close()}catch(e){}}
  const p=(skipSeq!=null)?{skip_snap:'1',after:String(skipSeq),after_ver:String(skipVer||0)}:null;
  es=new EventSource(api('/api/stream',p));
  es.addEventListener('snapshot',onSnapshot);
  es.addEventListener('assets',onAssets);
  es.addEventListener('batch',onBatch);
  es.addEventListener('done',()=>{$('livetx').textContent='DONE';});
  let badge='',rc='● reconnecting…';
  es.onerror=()=>{if(PHASE==='scanning'&&!_isSD())_esDrop=true;const b=$('statusbadge');if(b.textContent!==rc)badge=b.textContent;b.textContent=rc;_armPoll();};
  es.onopen=()=>{const b=$('statusbadge');if(badge&&b.textContent===rc)b.textContent=badge;_maybeStopPoll();};
}
function __boot(){
  _initVis();
  _restore();
  if(JOB)showShare();
  wireExport();
  window.__bootAssets=function(){
    const el=$('__assets');if(!el)return;
    try{
      const a=JSON.parse(el.textContent);el.remove();
      _assetsReady=true;
      if(typeof applyAssets==='function'){
        if(a&&Object.keys(a).length){_pAst=a;_schedCommit();}else maybeReplay();
      }
    }catch(e){if(typeof applyAssets==='function')fetch(api('/api/assets')).then(r=>r.json()).then(applyAssets).catch(()=>{});}
  };
  const _initEl=$('__init');
  if(_initEl){
    try{
      const _initSnap=JSON.parse(_initEl.textContent);
      _initEl.remove();
      onSnapshot({_snap:_initSnap});
      openStream(_initSnap.seq,_initSnap._ver||0);
    }catch(e){openStream();}
  }else{openStream();}
  _armPoll();_maybeStopPoll();
  if(D.addEventListener)D.addEventListener('visibilitychange',()=>{if(!D.hidden){_flushNow();if(es&&es.readyState!==1){_armPoll();_pollTick();}}});
  if(typeof loadSessions==='function'){
    loadSessions(true);if(!JOB)_ld._si=setInterval(()=>loadSessions(false),4000);
    if(!JOB&&D.addEventListener)D.addEventListener('visibilitychange',()=>{if(!JOB&&!D.hidden)loadSessions(true);});
  }
}
if(!U)__boot();
</script></body></html>
"""


def main():
    _tune_glibc_allocator()
    ap = argparse.ArgumentParser(description="Live 'watch the leaks grow' stream site.")
    ap.add_argument("--mode", choices=["report", "auto", "watch", "replay"], default="report")
    ap.add_argument("--watch", default=None,
                    help="Growing crawl checkpoint to tap (default: newest of "
                         "creatorj.crawl.json / campaigns/creatorj/…).")
    ap.add_argument("--replay", default=None,
                    help="Existing crawl.json to replay for a live demo/test.")
    ap.add_argument("--rate", type=float, default=45.0, help="Replay leaks/sec (approx).")
    ap.add_argument("--poll", type=float, default=2.0, help="Watch poll interval (s).")
    ap.add_argument("--demo-fallback", action="store_true",
                    help="In watch mode, replay the bundled crawl if no scan appears in ~20s "
                         "(default: stay patient and keep waiting).")
    ap.add_argument("--catch-up", action="store_true",
                    help="In watch mode, also stream leaks that already exist in the file at "
                         "launch (default: baseline them and stream only new discoveries).")
    ap.add_argument("--assets-dir", default=None,
                    help="Campaign dir with gallery/CSE assets (default: campaigns/<prefix>).")
    ap.add_argument("--prefix", default=os.environ.get("REPORT_PREFIX") or None,
                    help="Campaign prefix (default: $REPORT_PREFIX or from crawl filename).")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8090)))
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()

    def newest(*cands):
        got = [c for c in cands if c and os.path.exists(c)]
        return max(got, key=os.path.getmtime) if got else (cands[0] if cands else "")

    # In watch mode we poll BOTH the repo-root file (where a fresh full run writes) and the
    # campaigns copy, so the site catches the deep scan wherever it lands.
    watch_paths = ([args.watch] if args.watch else
                   ["creatorj.crawl.json", "campaigns/creatorj/creatorj.crawl.json"])
    replay_path = args.replay or newest("campaigns/creatorj/creatorj.crawl.json",
                                        "creatorj.crawl.json")

    # visual evidence catalog (gallery screenshots, CSE thumbnails, CSE grids)
    ref_path = replay_path or (watch_paths[0] if watch_paths else "")
    # Default: start EMPTY (0) — the report fills in live when you run a deep scan. Pass
    # --prefix <name> (or $REPORT_PREFIX) to open an existing campaign instead.
    prefix = args.prefix or ""
    assets_dir = args.assets_dir or (
        os.path.join(HERE, "campaigns", prefix)
        if prefix and os.path.isdir(os.path.join(HERE, "campaigns", prefix)) else HERE)

    # The bare landing page (/) is the shared LANDING session. In the default multi-user 'report'
    # mode it starts EMPTY (just the "Start a deep scan" box) and EACH scan mints its OWN session +
    # shareable /s/<slug> link, so many people scan and watch at once. A --prefix / REPORT_PREFIX
    # (the single-campaign VPS deploy) instead opens that campaign on the bare page.
    if prefix:
        LANDING.prefix = prefix
        LANDING.assets_dir = assets_dir
        try:
            LANDING.hub.assets = build_catalog(assets_dir, prefix)
        except Exception:
            pass
    print(f"   assets: {len(LANDING.hub.assets['gallery'])} gallery · {len(LANDING.hub.assets['cse'])} cse · "
          f"{len(LANDING.hub.assets['grids'])} grids  (dir={_rel(assets_dir)}, prefix={prefix or '—'})")
    print(f"   chat={'on' if _HAVE_CHAT else 'off'}  scan={'on' if SCAN_ENABLED else 'off'}  "
          f"dm={sum(1 for v in DM.values() if v)}/3  max_scans={MAX_LIVE_SCANS}")

    # Legacy stream-test modes (replay/watch/auto) drive the LANDING hub directly so the bare page
    # shows the stream; LANDING's own per-session producer is disabled so they don't fight over it.
    if args.mode in ("replay", "watch", "auto"):
        LANDING.auto = False

        def start_producer():
            if args.mode == "replay":
                producer_replay(LANDING.hub, replay_path, args.rate)
            elif args.mode == "watch":
                producer_watch(LANDING.hub, watch_paths, args.poll, replay_path, args.rate,
                               args.demo_fallback, args.catch_up)
            else:  # auto: ride a scan that's actively writing, else replay to demo the stream
                fresh = next((p for p in watch_paths if os.path.exists(p)
                              and time.time() - os.path.getmtime(p) < 120), None)
                if fresh:
                    producer_watch(LANDING.hub, watch_paths, args.poll, replay_path, args.rate,
                                   args.demo_fallback, args.catch_up)
                else:
                    producer_replay(LANDING.hub, replay_path, args.rate)

        threading.Thread(target=start_producer, daemon=True).start()
    elif prefix:
        LANDING.ensure_producer()          # keep the single campaign live on the bare page

    host = os.environ.get("HOST", "127.0.0.1")   # Docker/VPS sets 0.0.0.0
    srv = ThreadingHTTPServer((host, args.port), make_handler(PAGE.encode("utf-8")))
    srv.daemon_threads = True
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{args.port}/"
    print(f"== live leak report → {url}  (Ctrl-C to stop) ==")
    print(f"   mode={args.mode}  bind={host}:{args.port}  token={'on' if LIVE_TOKEN else 'off'}  "
          f"· each scan → its own /s/<slug> link")
    if not args.no_open:
        threading.Thread(target=lambda: (time.sleep(1.0), webbrowser.open(url)),
                         daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n   stopped.")


if __name__ == "__main__":
    main()
