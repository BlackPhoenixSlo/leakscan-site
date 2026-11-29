"""The CRM Contact link (GET /v1/creators/{id}?site_link=1): the watch's own Leaks minted as a public quick-scan row, so
TRACKER_SITE_URL?r=<slug> opens the site personalized for that Creator with no scan. One site_links row per minted slug
(every one is deleted with the watch); the newest is current. No external call: media only from media_gather's
per-handle cache, never a gather."""
import hashlib
import json
import os
import urllib.parse
from datetime import timedelta

import db
import media_gather
import tracker_db
import tracker_preview
from tracker_probe import log

KEEP = timedelta(days=2)
THROTTLE = timedelta(minutes=10)
PUBLIC_TIMEOUT = 1.0
RESULTS_MAX = 80
HIT_KINDS = ("page", "filehost", "telegram")
SOCIAL_URL = {"instagram": "https://www.instagram.com/{}/", "x": "https://x.com/{}"}


def site_url():
    return (os.environ.get("TRACKER_SITE_URL") or "").strip()


def url_for(base, slug):
    p = urllib.parse.urlsplit(base)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if k != "r"] + [("r", slug)]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path or "/", urllib.parse.urlencode(q), p.fragment))


def _public_profile(handle):
    with db._db(timeout=PUBLIC_TIMEOUT) as c:
        r = c.execute("SELECT json_extract(extra_json, '$.profile') FROM scans WHERE handle = ? COLLATE NOCASE "
                      "AND level = 'low' AND json_extract(extra_json, '$.profile') IS NOT NULL "
                      "AND json_extract(extra_json, '$.source') IS NOT 'tracker' "
                      "ORDER BY created_at DESC, rowid DESC LIMIT 1", (handle,)).fetchone()
    p = json.loads(r[0]) if r and r[0] else None
    return {**p, "avatar": False} if isinstance(p, dict) else None


def _identity_profile(w, plat):
    name = w["display_name"] or w["username"]
    return {"display_name": name, "first_name": name.split(" ")[0], "username": w["username"], "platform": plat,
            "accounts": [{"platform": k, "handle": w[k], "url": SOCIAL_URL[k].format(w[k])} for k in ("instagram", "x") if w[k]],
            "avatar": False, "generated_by": "tracker"}


def _thumbs(c, watch_id, ids):
    if not tracker_preview.on() or not ids:
        return []
    rows = c.execute("SELECT leak_id, thumb_url FROM leaks WHERE watch_id = ? AND kind = 'media' AND thumb_url IS NOT NULL",
                     (watch_id,)).fetchall()
    by = {r["leak_id"]: r["thumb_url"] for r in rows}
    out = []
    for i in ids:
        u = by.get(i)
        if u and tracker_preview.allowed(u) and u not in out:
            out.append(u)
    return out


def build(c, w, ls):
    """-> (hits, extra, sig) for the watch's non-gone Leaks, or None when there are none."""
    ls = [x for x in ls if x["pill"] != "gone"]
    if not ls:
        return None
    plat = f"{w['platform']}.com"
    by = {}
    for x in ls:
        if x["kind"] not in HIT_KINDS:
            continue
        h = by.get(x["leak_site"])
        if h is None:
            h = by[x["leak_site"]] = {"domain": x["leak_site"], "url": x["url"], "occurrences": 0, "method": "tracker",
                                      "alias": None, "live": False, "title": (x["title"] or "")[:120]}
        h["occurrences"] += 1
        if x["pill"] == "live" and not h["live"]:
            h.update(live=True, url=x["url"], title=(x["title"] or "")[:120])
    hits = sorted(by.values(), key=lambda h: h["occurrences"], reverse=True)
    pages = [x for x in ls if x["kind"] == "page"]
    results = [{"title": (x["title"] or "")[:200], "link": x["url"], "snippet": "", "thumb": None, "domain": x["leak_site"],
                "kind": "page"} for x in pages[:RESULTS_MAX]]
    images = _thumbs(c, w["watch_id"], [x["leak_id"] for x in ls if x["kind"] == "media" and x["preview"]])
    mega = [{"url": x["url"], "host": x["leak_site"], "via": x["leak_site"], "title": (x["title"] or "")[:200], "size": None,
             "images": None, "videos": None, "age": None, "status": "live"} for x in ls if x["kind"] == "mega"]
    socials = {k: w[k] for k in ("instagram", "x") if w[k]}
    extra = {"profile": _public_profile(w["username"]) or _identity_profile(w, plat), "socials": socials, "images": images,
             "results": results, "google_total": len(pages), "mega": mega, "source": "tracker"}
    sig = hashlib.sha256(json.dumps([plat, w["username"], hits, extra, sorted((x["url"], x["pill"]) for x in ls)],
                                    sort_keys=True).encode()).hexdigest()
    return hits, extra, sig


def _exists(slug):
    with db._db(timeout=PUBLIC_TIMEOUT) as c:
        return c.execute("SELECT 1 FROM scans WHERE slug = ?", (slug,)).fetchone() is not None


def _copy_media(slug, platform, handle):
    try:
        g = media_gather._Gallery(slug)
        if g.from_cache(media_gather.cache_key(platform, handle)):
            g.finish()
    except Exception as e:
        log(f"tracker site link media copy failed: {type(e).__name__}")


def _slug(c, w, built):
    hits, extra, sig = built
    now = tracker_db.now_dt()
    cur = c.execute("SELECT slug, sig, minted_at FROM site_links WHERE watch_id = ? ORDER BY minted_at DESC, rowid DESC LIMIT 1",
                    (w["watch_id"],)).fetchone()
    if cur:
        age, live = now - tracker_db.parse(cur["minted_at"]), _exists(cur["slug"])
        if age < THROTTLE:
            return cur["slug"] if live else None
        if live and cur["sig"] == sig and age < KEEP:
            return cur["slug"]
    plat = f"{w['platform']}.com"
    slug = db.insert_scan(hits, handle=w["username"], level="low", platform=plat, status="complete", extra=extra,
                          timeout=PUBLIC_TIMEOUT)
    try:
        c.execute("INSERT INTO site_links (slug, watch_id, sig, minted_at) VALUES (?,?,?,?)",
                  (slug, w["watch_id"], sig, tracker_db.fmt(now)))
    except Exception:
        with db._db(timeout=PUBLIC_TIMEOUT) as p:
            p.execute("DELETE FROM scans WHERE slug = ?", (slug,))
        raise
    _copy_media(slug, plat, w["username"])
    return slug


def contact_url(c, w, ls):
    """The watch's Contact link, or None (no TRACKER_SITE_URL, nothing to show, throttled, any failure). Never raises."""
    base = site_url()
    if not base:
        return None
    try:
        built = build(c, w, ls)
        slug = built and _slug(c, w, built)
        return url_for(base, slug) if slug else None
    except Exception as e:
        log(f"tracker site link failed: {type(e).__name__}")
        return None


def drop(c, watch_id):
    """Forget the watch's minted slugs (inside the caller's transaction) -> the slugs; purge_public() them after commit."""
    slugs = [r[0] for r in c.execute("SELECT slug FROM site_links WHERE watch_id = ?", (watch_id,))]
    c.execute("DELETE FROM site_links WHERE watch_id = ?", (watch_id,))
    return slugs


def purge_public(slugs):
    """Each slug's public row and media dir; never raises."""
    for s in slugs:
        try:
            db.delete_scan(s)
            media_gather.drop_media(s)
        except Exception as e:
            log(f"tracker site link purge failed: {type(e).__name__}")
