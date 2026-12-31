"""Mega folders offered under a creator's names on two public pack indexes, leakshaven.com and onlyshare.io.

Both answer a free JSON search without a login. The mega.nz URL itself sits behind a captcha or an ad link and is never
fetched: a pack's url is its own page on the index, which is also the takedown target. live_stream_site.py searches at
the start of a scan, keeps the packs in {prefix}.mega.json and folds them into the report.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LEAKSHAVEN = "https://api.leakshaven.com/content"
ONLYSHARE = "https://onlyshare.io/api/sheet-data/"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/147.0.0.0 Safari/537.36")
MAX_NAMES = 8
PAGES = 3           # onlyshare answers 10 a page; leakshaven 30 in one (it refuses more)
BUDGET = 40.0       # s for one creator, both indexes
_ID = re.compile(r"[\w-]{1,64}")
_CODE = re.compile(r"/s\?([\w-]{1,40})$")   # onlyshare's older links are on a lapsed domain; the code works on the new one


def _words(s) -> list:
    return re.findall(r"[a-z0-9]+", str(s or "").lower())


def names_it(title, keys) -> bool:
    """A run of whole words of the title spells one of the names: "Jane_Doe 5 GB" is janedoe, "janedoex" is not."""
    w = _words(title)
    return any("".join(w[i:j]) in keys for i in range(len(w)) for j in range(i + 1, len(w) + 1))


def _num(v) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 else 0


def _get(url: str, params: dict, deadline: float) -> dict:
    left = min(15.0, deadline - time.monotonic())
    if left <= 0:
        raise TimeoutError
    req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}",
                                 headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=left) as r:
        return json.loads(r.read(3_000_000))


def _leakshaven(name, deadline):
    for p in _get(LEAKSHAVEN, {"search": name, "count": 30, "sorting": "NEWEST"}, deadline)["content"]:
        if p.get("deleted") or not _ID.fullmatch(str(p.get("id") or "")):
            continue
        info = p.get("info") or {}
        yield {"url": f"https://leakshaven.com/?id={p['id']}", "title": p.get("title"), "size": _num(info.get("size")),
               "videos": _num(info.get("videos")), "images": _num(info.get("images")), "posted": p.get("createdAt")}


def _onlyshare(name, deadline):
    for n in range(1, PAGES + 1):
        page = _get(ONLYSHARE, {"format": "json", "search": name, "page": n}, deadline)
        for p in page["results"]:
            code = _CODE.search(p.get("download_url") or "")
            if code:
                yield {"url": f"https://onlyshare.info/s?{code[1]}", "title": p.get("display_title") or p.get("title"),
                       "size": _num((p.get("link_size_gb") or 0) * 1e9), "videos": _num(p.get("link_video_count")),
                       "images": _num(p.get("link_image_count")), "posted": p.get("publish_date")}
        if not page.get("next"):
            return


INDEXES = {"leakshaven.com": _leakshaven, "onlyshare.io": _onlyshare}


def search(names) -> tuple:
    """(packs whose title carries one of the names, newest first; the indexes that failed). Never raises."""
    terms = {}
    for n in names:
        key = "".join(_words(n))
        if len(key) >= 4:                           # a shorter name is a common word in titles
            terms.setdefault(key, str(n).strip().lstrip("@"))
    terms = dict(list(terms.items())[:MAX_NAMES])
    deadline = time.monotonic() + BUDGET
    found, failed = {s: {} for s in INDEXES}, set()

    def run(site):
        for term in terms.values():
            try:
                for p in INDEXES[site](term, deadline):
                    if names_it(p["title"], terms):
                        found[site][p["url"]] = dict(p, title=str(p["title"])[:120], site=site,
                                                     posted=str(p["posted"] or "")[:10])
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                failed.add(site)

    threads = [threading.Thread(target=run, args=(s,), daemon=True) for s in INDEXES]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    packs = [p for by_url in found.values() for p in by_url.values()]
    return sorted(packs, key=lambda p: p["posted"], reverse=True), sorted(failed)


def save(path: str, packs: list) -> None:
    tmp = f"{path}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(packs, fh)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def load(path: str) -> list:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def fold(rep: dict, packs: list) -> None:
    """Count the packs in a report like any other leak page: totals, sites and the links by domain."""
    rep["mega"] = packs
    rows = {d["domain"]: d for d in rep["domains"]}
    for p in packs:
        links = rep["by_domain"].setdefault(p["site"], [])
        if any(x["url"] == p["url"] for x in links):
            continue
        links.append({"url": p["url"], "kind": "page", "bucket": "LIKELY"})
        if p["site"] not in rows:
            rows[p["site"]] = {"domain": p["site"], "n": 0, "likely": 0}
            rep["domains"].append(rows[p["site"]])
        for row, keys in ((rows[p["site"]], ("n", "likely")), (rep, ("total", "likely", "pages"))):
            for k in keys:
                row[k] += 1
    rep["domains"].sort(key=lambda d: -d["n"])
