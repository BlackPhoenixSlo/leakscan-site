"""Leak-site images: a live page Leak keeps one image from its own page (leaks.site_thumb_blob / site_thumb_mime /
site_thumb_at), served by the thumb route as a `site` preview when the Creator has no Google tile (owner 2026-11-30:
"fill those images ... dont leave it blank"). The page is fetched through tracker_probe's SSRF-checked Fetcher, its
og:image / <img> candidates scored for the Creator's handle (candidates()), and the first one that fetches as a real
image is downscaled to MAX_SIDE and kept. A page is retried after RETRY_DAYS when it gave nothing; logs hold counts."""
import concurrent.futures as _cf
import io
import json
import os
import re
import threading
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import tracker_db as tdb
import tracker_preview
import tracker_probe
import tracker_rules as rules

MAX_SIDE = 400
QUALITY = 70
MAX_PIXELS = 40_000_000
RAW_KEEP = 600 * 1024
PAGE_MAX = 1024 * 1024
TOP = 3
RUN_CAP = 400
RETRY_DAYS = 7
PER_HOST = 2
WORKERS = 8
_JUNK = re.compile(r"logo|blank|sprite|icon|bann|widget|ava\.jpg|placeholder|/ads?/|\.svg|\.gif|emoji|avatar", re.I)
_LEAKY = re.compile(r"leak|nude|onlyfans", re.I)
_NOT = re.compile(r"[^a-z0-9]")
_image_fetch = None


def set_image_fetcher(fn):
    """fn(url, referer) -> (status, bytes), or None for tracker_probe.Fetcher(raw=True)."""
    global _image_fetch
    _image_fetch = fn


def _images():
    if not _image_fetch and os.environ.get("TRACKER_FETCHER") == "stub":
        return lambda url, referer: (0, b"")
    return _image_fetch or tracker_probe.Fetcher(raw=True, max_body=tracker_preview.MAX_BYTES,
                                                 accept="image/avif,image/webp,image/*;q=0.8")


class _Imgs(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = []

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "meta" and (a.get("property") or a.get("name") or "").lower() in ("og:image", "twitter:image"):
            self.found.append((a.get("content", ""), {"og": True}))
        elif tag == "img":
            src = a.get("data-src") or a.get("data-lazy-src") or a.get("data-original") or a.get("src", "")
            self.found.append((src, a))


def _small(a):
    for k in ("width", "height"):
        try:
            if int(re.sub(r"\D", "", a.get(k, "")) or 999) <= 60:
                return True
        except ValueError:
            pass
    return False


def candidates(page_url, html, names):
    """The page's likely Leak images, best first, at most TOP: http(s) URLs scored +3 when a name of the Creator is in
    the URL, +2 og:image, +1 an alt naming her or reading like a leak; -2 avatar-ish classes; below 1 dropped."""
    p = _Imgs()
    try:
        p.feed(html or "")
    except Exception:
        pass
    keys = [k for k in (_NOT.sub("", n.lower()) for n in names) if len(k) >= 3]
    scored, seen = [], set()
    for i, (src, a) in enumerate(p.found):
        try:
            url = urljoin(page_url, src.strip())
            scheme = urlsplit(url).scheme
        except ValueError:
            continue
        if scheme not in ("http", "https") or url in seen or _JUNK.search(url) or _small(a):
            continue
        seen.add(url)
        flat, alt = _NOT.sub("", url.lower()), a.get("alt", "")
        score = (3 if any(k in flat for k in keys) else 0) + (2 if a.get("og") else 0) \
            + (1 if any(k in _NOT.sub("", alt.lower()) for k in keys) or _LEAKY.search(alt) else 0) \
            - (2 if re.search(r"avatar|rounded-full|profile", a.get("class", ""), re.I) else 0)
        if score >= 1:
            scored.append((-score, i, url))
    return [u for _, _, u in sorted(scored)][:TOP]


def shrink(data):
    """Image bytes -> (mime, bytes) at most MAX_SIDE a side as JPEG, the bytes as they are when small and Pillow can't
    read them, else None."""
    mime = tracker_preview.sniff(data or b"")
    if not mime:
        return None
    try:
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = MAX_PIXELS
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > MAX_PIXELS or min(im.size) < 64:
                return None
            im.draft("RGB", (MAX_SIDE, MAX_SIDE))
            im = im.convert("RGB")
            im.thumbnail((MAX_SIDE, MAX_SIDE))
            out = io.BytesIO()
            im.save(out, "JPEG", quality=QUALITY, optimize=True)
            return "image/jpeg", out.getvalue()
    except Exception:
        return (mime, data) if len(data) <= RAW_KEEP else None


def grab(url, names, page=None, image=None):
    """One page URL -> (mime, bytes) of its first candidate that fetches as an image, else None. Never raises."""
    page, image = page or tracker_probe.fetcher(max_body=PAGE_MAX), image or _images()
    try:
        status, html = page(url)
        if status != 200 or not html:
            return None
        for src in candidates(url, html, names):
            st, body = image(src, url)
            got = shrink(body) if st == 200 and body else None
            if got:
                return got
    except Exception:
        return None
    return None


_SELECT = ("SELECT l.url_key, l.url, w.username, w.aliases_json FROM leaks l JOIN watches w ON w.watch_id = l.watch_id "
           "JOIN probe_state p ON p.leak_id = l.leak_id WHERE l.kind = 'page' AND w.paused = 0 AND w.deleted_at IS NULL "
           "AND p.last_status = 'live' AND l.site_thumb_blob IS NULL "
           "AND (l.site_thumb_tried_at IS NULL OR l.site_thumb_tried_at < ?) ")


def run(watch_ids=None, cap=RUN_CAP):
    """Fetch an image for every live page Leak of these (None: all) watches that has none and was not tried within
    RETRY_DAYS, one fetch per url_key applied to every Leak with that key -> {keys, stored}. Previews off: nothing."""
    if not tracker_preview.on() or (watch_ids is not None and not watch_ids):
        return {"keys": 0, "stored": 0}
    ids = list(watch_ids or ())
    since = tdb.plus(tdb.now(), days=-RETRY_DAYS)
    some = f"AND l.watch_id IN ({','.join('?' * len(ids))}) " if ids else ""
    with tdb.db() as c:
        due = {}
        for r in c.execute(_SELECT + some + "ORDER BY l.created_at", (since, *ids)):
            names = due.setdefault(r["url_key"], (r["url"], set()))[1]
            names.update([r["username"], *json.loads(r["aliases_json"] or "[]")])
    todo = list(due.items())[:cap]
    hosts = {}
    for _, (u, _) in todo:
        hosts.setdefault(rules.registrable_domain(u) or u, threading.BoundedSemaphore(PER_HOST))
    page, image, stored = tracker_probe.fetcher(max_body=PAGE_MAX), _images(), []

    def one(item):
        key, (url, names) = item
        with hosts[rules.registrable_domain(url) or url]:
            got = grab(url, sorted(n for n in names if n), page, image)
        at = tdb.now()
        with tdb.db() as c:
            if got:
                c.execute("UPDATE leaks SET site_thumb_blob = ?, site_thumb_mime = ?, site_thumb_at = ?, "
                          "site_thumb_tried_at = ? WHERE url_key = ? AND kind = 'page'", (got[1], got[0], at, at, key))
                stored.append(key)
            else:
                c.execute("UPDATE leaks SET site_thumb_tried_at = ? WHERE url_key = ? AND kind = 'page'", (at, key))

    with _cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        list(ex.map(one, todo))
    tracker_probe.log(f"tracker sitethumbs keys={len(todo)} stored={len(stored)}")
    return {"keys": len(todo), "stored": len(stored)}
