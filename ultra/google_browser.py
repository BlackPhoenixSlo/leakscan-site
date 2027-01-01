"""Google web + image results rendered in Browserbase, as rows in cse_scanner's shapes. Used by build_cse.py.

Routes, cheapest first (owner 2027-01-01): `direct` (no proxy, a few sessions in different regions share the pages,
because about half of them meet a captcha), then the CSE API (build_cse), then `proxy` (one session at a time, billed
per GB) only when both gave nothing. A captcha, consent or JS page is a wall, logged as such, never "0 results".

Proxy budget: LIMIT bytes per client, for ever, over all sessions and rescans. The ledger on the data volume reserves a
session's allowance before it opens and settles it with Browserbase's own proxyBytes; a killed session or an unknown
size stays charged in full, and a missing or unreadable ledger means no proxy. Create it once per volume:
    python3 google_browser.py init webscans
Session URLs carry a token and the scan log is public: only exception type names are ever logged."""
import asyncio
import collections
import contextlib
import fcntl
import hashlib
import html
import ipaddress
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlencode, urlsplit

from netloc import registrable_domain

API = "https://api.browserbase.com/v1"
LIMIT = 10_000_000         # owner: proxy bytes per client, all sessions and rescans together
RESERVE = 7_500_000        # most one proxied session may use
MARGIN = 4_700_000         # stop this far below the allowance: Chrome fetches up to 6.3 MB of a page before it reports it
PAGE_MAX = 1_800_000       # a page is opened only with this much left: while it loads its unpacked size counts (images 1.65 MB)
THROTTLE = 1_500_000       # proxied page bytes/s, so that little more is fetched until the cut arrives
USD_GB, USD_HOUR = 12, 0.12
SESSION_S = 90             # Browserbase ends a session by itself after this (its minimum is 60)
ENOUGH_IMAGES = 40         # build_cse keeps 40 thumbnails
MAX_EXCLUDE = 8            # Google ignores words past the 32nd
REGIONS = ("us-east-1", "eu-central-1", "us-west-2", "ap-southeast-1")
LEDGER, LOADS, SAVED = "google_proxy_ledger.json", "google_loads.json", "google_saved"
CONSENT = [{"name": "SOCS", "value": "CAISHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiAo_CmBg",
            "domain": ".google.com", "path": "/"}]


def _env(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def _keys():
    return os.environ.get("BROWSERBASE_API_KEY", ""), os.environ.get("BROWSERBASE_PROJECT_ID", "")


def configured():
    return all(_keys())


# ── files on the data volume ─────────────────────────────────────────────────
def _write(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".google.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.remove(tmp)
        raise


@contextlib.contextmanager
def _locked(path, default=None):
    """The JSON dict at `path`, written back on a clean exit, one holder at a time across processes. Raises when the
    file is missing (and there is no `default`) or unreadable."""
    with open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            if default is None:
                raise
            data = default
        yield data
        _write(path, data)


def _ids(names):
    """Hashed ids of a client's names: 'Jane_Doee' and 'janedoee' are one client."""
    norm = (re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", n or "").casefold()) for n in names)
    return list(dict.fromkeys(hashlib.sha256(n.encode()).hexdigest()[:20] for n in norm if n))


class Ledger:
    """{"gap": n, "clients": [{"ids": [...], "spent": bytes, "open": {reservation: bytes}}]}"""

    def __init__(self, state_dir):
        self.path = os.path.join(state_dir, LEDGER)

    def reserve(self, names):
        """-> (reservation, bytes the session may use before it must stop) or None: no budget or no usable ledger."""
        ids = _ids(names)
        try:
            with _locked(self.path) as d:
                sizes = [d["gap"]] + [n for c in d["clients"] for n in (c["spent"], *c["open"].values())]
                if any(type(n) is not int or n < 0 for n in sizes):     # a damaged entry may be this client's: no proxy
                    return None
                mine = [c for c in d["clients"] if set(c["ids"]) & set(ids)]
                c = {"ids": sorted({i for m in mine for i in m["ids"]} | set(ids)),
                     "spent": sum(m["spent"] for m in mine), "open": {k: v for m in mine for k, v in m["open"].items()}}
                allow = min(RESERVE, LIMIT - c["spent"] - sum(c["open"].values()))
                stop = allow - MARGIN - d["gap"]
                if not ids or stop < PAGE_MAX:
                    return None
                rid = uuid.uuid4().hex
                c["open"][rid] = allow
                d["clients"] = [m for m in d["clients"] if m not in mine] + [c]
            return rid, stop
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def settle(self, rid, counted, billed):
        """Charge a closed session Browserbase's count, the whole reservation when that is unknown (None)."""
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError), _locked(self.path) as d:
            c = next(c for c in d["clients"] if rid in c["open"])
            allow = c["open"].pop(rid)
            c["spent"] += max(allow, counted) if billed is None else billed
            d["gap"] = max(d["gap"], (billed or 0) - counted)   # our count ran low: every later session stops earlier


def init_ledger(state_dir):
    path = os.path.join(state_dir, LEDGER)
    if os.path.exists(path):
        raise SystemExit(f"{path} exists, left as it is")
    _write(path, {"gap": 0, "clients": []})


def forget(state_dir, names):
    """A deleted scan takes the client's saved results with it; what the proxy cost stays in the ledger."""
    for i in _ids(names):
        with contextlib.suppress(OSError):
            os.remove(os.path.join(state_dir, SAVED, i + ".json"))


# ── the results page ─────────────────────────────────────────────────────────
_IDS = re.compile(r"""\sid=["']?(rso|search|captcha-form|recaptcha)["'\s>]""")
_FIRST = re.compile(r"""\sid=["']?rso["'\s>]|\sdata-lpage=""")
_NO_RESULTS = ("did not match any", "no results found for", "looks like there aren")
_TAG = re.compile(r"<[^>]+>")
_TILE = re.compile(r'<div\b[^>]*\bdata-lpage="([^"]+)"[^>]*>')
_THUMB = re.compile(r'<img\b[^>]*?\ssrc="(data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/=]+)"[^>]*>')
_ALT = re.compile(r'\balt="([^"]*)"')
_HEAD = re.compile(r'<h3\b[^>]*>(.*?)</h3>|<div\b[^>]*\brole="heading"[^>]*>(.*?)</div>', re.S)
_SNIP = re.compile(r'<div\b[^>]*class="[^"]*\bVwiC3b\b[^"]*"[^>]*>(.*?)</div>', re.S)
_CITE = re.compile(r'<cite\b[^>]*>\s*(https?://[^\s<]+)')
_HREF = re.compile(r'\bhref="([^"]+)"')
_STATS = re.compile(r'result-stats\\?">[^<\\]*?([\d,]+) results?')    # still inside a script when those are blocked
WALLS = ("captcha", "consent", "js")


def classify(url, page):
    """"captcha" | "consent" | "js" (walls) | "results" | "none" (Google says so) | "shell" (results frame, empty)."""
    parts, ids = urlsplit(url), set(_IDS.findall(page))
    first = _FIRST.search(page)
    if (parts.hostname or "").startswith("consent."):
        return "consent"
    if "/sorry/" in parts.path or ids & {"captcha-form", "recaptcha"}:
        return "captcha"
    low = page[:first.start() if first else None].lower()     # Google says it above the results; a snippet may say it too
    if any(t in low for t in _NO_RESULTS):
        return "none"
    if "rso" in ids or "data-lpage=" in page:
        return "results"
    return "shell" if "search" in ids else "js"


def _text(s):
    return " ".join(html.unescape(_TAG.sub(" ", s)).split())


def _host(url):
    try:
        h = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    if not re.fullmatch(r"[\w.:-]+", h):                # markup in the address: hosts are shown on the page
        return ""
    return h[4:] if h.startswith("www.") else h


def _public(url):
    """An http(s) address on a public host: links come from outside and end up on the page and in the crawl's seeds."""
    h = _host(url).rstrip(".")
    if not url.startswith(("http://", "https://")) or "." not in h and ":" not in h or h.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        return ipaddress.ip_address(h).is_global
    except ValueError:
        return not h.rsplit(".", 1)[-1].isdigit()


def parse_images(page):
    """Rows like cse_scanner._parse_image_items; `image` is the tile's inline data: thumbnail."""
    tiles, out = list(_TILE.finditer(page)), []
    for t, nxt in zip(tiles, tiles[1:] + [None]):
        m = _THUMB.search(page, t.end(), nxt.start() if nxt else len(page))
        if m:
            alt = _ALT.search(m[0])
            out.append({"image": m[1], "full": "", "host": _host(html.unescape(t[1])),
                        "title": html.unescape(alt[1]) if alt else ""})
    return out


def parse_web(page):
    """Rows like cse_scanner._parse_items, one per titled result, plus `site`: the address shown under the title.
    `link` may still be Google's /goto redirect."""
    out, heads = [], list(_HEAD.finditer(page))
    for h, nxt in zip(heads, heads[1:] + [None]):
        a = page.rfind("<a ", 0, h.start())
        if a < 0 or "</a>" in page[a:h.start()]:
            continue                                    # a heading that is no link ("People also ask")
        href = _HREF.search(page, a, page.find(">", a) + 1)
        link = html.unescape(href[1]) if href else ""
        if link.startswith("/url?"):
            link = parse_qs(urlsplit(link).query).get("q", [""])[0]
        if link.startswith(("http://", "https://", "/goto?")):
            end = nxt.start() if nxt else len(page)
            sn, cite = _SNIP.search(page, h.end(), end), _CITE.search(page, h.end(), end)
            site = html.unescape(cite[1]) if cite else ""
            out.append({"title": _text(h[1] or h[2] or ""), "link": link, "snippet": _text(sn[1]) if sn else "",
                        "host": _host(link), "image": None, "site": site if _public(site) else ""})
    return out


class _NoFollow(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


_WAIT = re.compile(r"\bdelayMillis=(\d+)")


def _open_link(link):
    """-> (where a /goto link leads or "", seconds Google asks to wait before the next try; None: no use trying)"""
    req = urllib.request.Request("https://www.google.com" + link, headers={"User-Agent": "curl/8.7.1"})
    try:
        with urllib.request.build_opener(_NoFollow).open(req, timeout=5) as r:
            m = _WAIT.search(r.read().decode("utf-8", "replace"))
            return "", int(m[1]) / 1000 if m else None
    except urllib.error.HTTPError as e:
        return e.headers.get("Location") or "", None
    except OSError:
        return "", None


def open_links(pages, seconds):
    """Rows with their real links, Google's own pages and repeats left out. Google hands out the links of one results
    page every 4-5 s and says so; keeping to that opened 50 of 50 (47 s, 5 pages side by side, no browser, no proxy).
    A link that is not open after `seconds` becomes the site's address. -> (rows, how many of those)"""
    end = time.monotonic() + seconds

    def one_page(rows):
        out = []
        for r in rows:
            link, wait = r["link"], 0
            while link.startswith("/") and wait is not None and time.monotonic() + wait < end:
                time.sleep(wait)
                target, wait = _open_link(r["link"])
                link = target or link
            # a link that leads to Google itself is its captcha or consent page: the site is what is known
            out.append(link if _public(link) and registrable_domain(link) != "google.com" else "")
        return out

    with ThreadPoolExecutor(8) as ex:
        links = [x for page in ex.map(one_page, pages) for x in page]
    out = {}
    for r, link in zip([r for page in pages for r in page], links):
        link = link or r["site"]
        if link and registrable_domain(link) != "google.com":
            out.setdefault(link, {**{k: v for k, v in r.items() if k != "site"}, "link": link, "host": _host(link)})
    return list(out.values()), links.count("")


def _total(page):
    m = _STATS.search(page)
    return m[1].replace(",", "") if m else None


# ── Browserbase ──────────────────────────────────────────────────────────────
def _rest(method, path, body=None, timeout=10):
    req = urllib.request.Request(API + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-BB-API-Key": _keys()[0], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


async def _playwright():
    from playwright.async_api import async_playwright   # lazy: only this route needs it
    return await async_playwright().start()


# proxied: of google.com only the pages themselves and the captcha; Chrome's throttle does not slow the rest down
_BLOCK_PAID = [{"urlPattern": "https://*google.com/*", "resourceType": t} for t in ("XHR", "Fetch", "Ping", "Script", "Other")]
_BLOCK = {"patterns": [{"urlPattern": "*", "resourceType": t} for t in ("Image", "Media", "Font", "Stylesheet")]
          + [{"urlPattern": p} for p in ("*/xjs/*", "*/shared_dict/*", "*/complete/s*")]}


class _Session:
    """One connected Browserbase session: its page and the bytes it has used so far."""

    def __init__(self, sid, rid, stop):
        self.id, self.rid, self.stop = sid, rid, stop
        self.t0, self.got, self.live, self.over = time.monotonic(), 0, 0, asyncio.Event()
        self.browser = self.page = self.cdp = None
        self.hosts = {}

    async def attach(self, pw, url):
        self.browser = await pw.chromium.connect_over_cdp(url, timeout=15000)
        ctx = self.browser.contexts[0]
        self.page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await ctx.add_cookies(CONSENT)
        self.cdp = await ctx.new_cdp_session(self.page)
        self.cdp.on("Network.requestWillBeSent", self._request)
        self.cdp.on("Network.dataReceived", self._data)
        self.cdp.on("Network.loadingFinished", self._finished)
        self.cdp.on("Fetch.requestPaused", lambda e: asyncio.ensure_future(self._paused(e)))
        await self.cdp.send("Network.enable")
        await self.cdp.send("Fetch.enable", {"patterns": _BLOCK["patterns"] + (_BLOCK_PAID if self.rid else [])})
        if self.rid:
            await self.cdp.send("Network.emulateNetworkConditions", {
                "offline": False, "latency": 0, "downloadThroughput": THROTTLE, "uploadThroughput": -1})

    def _request(self, e):
        host = urlsplit(e["request"]["url"]).hostname or ""
        self.hosts[e["requestId"]] = [host.endswith("google.com"), 0, 0]    # proxied?, bytes in `live`, in `got`
        self._count(e, 0, 0, 2000)                      # the request and both header blocks

    def _data(self, e):
        """Chrome reports 0 encoded bytes for a page until it is complete: until then its unpacked size counts."""
        enc = e.get("encodedDataLength", 0)
        self._count(e, max(enc, e.get("dataLength", 0)), enc)

    def _count(self, e, n, sure, extra=0):
        r = self.hosts.get(e["requestId"])
        if r and r[0]:                                  # only google.com goes through the proxy
            r[1] += n
            r[2] += sure
            self.got += sure
            self.live += n + extra
            if self.rid and self.live >= self.stop and not self.over.is_set():
                self.over.set()

    def _finished(self, e):
        r = self.hosts.get(e["requestId"])
        if r:
            size = max(r[2], e.get("encodedDataLength", 0))
            self._count(e, size - r[1], size - r[2])

    async def _paused(self, e):
        keep = "/recaptcha/" in e["request"]["url"]     # the solver needs its images and styles
        with contextlib.suppress(Exception):
            await self.cdp.send("Fetch.continueRequest" if keep else "Fetch.failRequest",
                                {"requestId": e["requestId"], **({} if keep else {"errorReason": "BlockedByClient"})})

    async def load(self, url, wall_s):
        """-> (kind, page html). Waits up to wall_s for a challenge page to turn into results."""
        t0 = time.monotonic()
        await self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
        while True:
            try:
                page = await self.page.content()
                kind = classify(self.page.url, page)
            except Exception:                           # read while the page moved on to the next one
                page, kind = "", "js"
            waited = time.monotonic() - t0
            if kind in ("results", "none") or (kind == "shell" and waited > 4) or waited > wall_s:
                return kind, page
            await asyncio.sleep(0.4)


class Google:
    """One scan's Google results: run("direct") or run("proxy") fills `images`, `web` and `total`. Never raises."""

    def __init__(self, names, state_dir, log=print):
        self.names, self.dir, self.log = names, state_dir, log
        self.queries, self.on_images = {"images": [], "web": []}, None      # build_cse sets both
        self.images, self.web, self.total = [], [], None
        self.ledger = Ledger(state_dir)
        self.open, self.lock = set(), threading.Lock()
        self.sessions = self.pages = self.proxy_bytes = 0
        self.seconds = self.browser_s = 0.0

    def save(self, images, web, total):
        """Keep the client's results for a later scan that gets none. An empty part never replaces a good one."""
        ids = _ids(self.names)
        if not ids or not (images or web):
            return
        old = {} if images and web else self.load_saved()
        with contextlib.suppress(OSError):
            os.makedirs(os.path.join(self.dir, SAVED), exist_ok=True)
            _write(os.path.join(self.dir, SAVED, ids[0] + ".json"),
                   {"ids": ids, "images": images[:ENOUGH_IMAGES] or old.get("images", []), "web": web or old.get("web", []),
                    "total": total if web else old.get("total")})

    def load_saved(self):
        """Saved under any of the client's names, by a scan that knew this one's too: one shared alias may be another model."""
        ids = _ids(self.names)
        for i in ids:
            with contextlib.suppress(OSError, ValueError, KeyError, TypeError), \
                    open(os.path.join(self.dir, SAVED, i + ".json"), encoding="utf-8") as fh:
                d = json.load(fh)
                if ids[0] in d["ids"]:
                    return d
        return {}

    def run(self, route):
        if not configured():
            return
        proxied = route == "proxy"
        t0, s0, p0 = time.monotonic(), self.sessions, self.pages
        self.seen, self.capped = collections.Counter(), ""
        self.closing, self.closers = False, []
        self.web_pages = []
        # Google's own pages: the first per kind, then the other seeds while there is not enough yet
        img, web = self.queries["images"], self.queries["web"]
        order = ([("images", img[0]), ("web", web[0])] if proxied else
                 [("images", img[0]), ("web", web[0]), ("web", web[1])] + [("images", q) for q in img[1:2]]
                 + [("web", q) for q in web[2:_env("GOOGLE_BB_WEB_PAGES", 5)]])
        self.jobs = [{"kind": k, "q": q, "since": 0.0, "done": False} for k, q in order]
        workers, self.max_sessions, budget = (
            (1, s0 + _env("GOOGLE_BB_PROXY_SESSIONS", 2), _env("GOOGLE_BB_PROXY_SECONDS", 40)) if proxied else
            (_env("GOOGLE_BB_RACE", 3), s0 + _env("GOOGLE_BB_SESSIONS", 4), _env("GOOGLE_BB_SECONDS", 40)))
        old = None
        with contextlib.suppress(ValueError):           # not the main thread: no handler to set
            old = signal.signal(signal.SIGTERM, self._killed)
        try:
            asyncio.run(self._all(proxied, workers, budget))
        except Exception as e:
            self.seen[type(e).__name__] += 1
        finally:
            for sid in list(self.open):                 # normally none: _close released them
                self._release(sid)
            if old is not None:
                signal.signal(signal.SIGTERM, old)
        t1 = time.monotonic()
        self.web, closed = open_links(self.web_pages, _env("GOOGLE_LINK_SECONDS", 45))
        t2 = time.monotonic()
        self.seconds += t2 - t0
        self.log(f"{route}: {len(self.images)} images, {len(self.web)} web results in {t1 - t0:.1f} s + {t2 - t1:.1f} s "
                 "opening links · "
                 f"{self.sessions - s0} session(s), {self.pages - p0} page load(s): "
                 + (", ".join(f"{n}x {k}" for k, n in self.seen.items()) or "none")
                 + (f" · {closed} link(s) known by site only" if closed else "")
                 + (f" · stopped: {self.capped}" if self.capped else ""))

    async def _all(self, proxied, workers, budget):
        asyncio.get_running_loop().set_exception_handler(lambda *a: None)   # its default prints session URLs
        pw = await asyncio.wait_for(_playwright(), 10)
        try:
            tasks = [asyncio.create_task(self._worker(pw, proxied)) for _ in range(workers)]
            end, late = time.monotonic() + budget, tasks
            while late and self._left() and time.monotonic() < end:
                _, late = await asyncio.wait(late, timeout=0.3)
            if late and self._left():
                self.capped = self.capped or f"{budget} s"
            self.closing = True
            for t in late:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*self.closers, return_exceptions=True)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pw.stop(), 3)

    def _left(self):
        return [j for j in self.jobs if not j["done"]
                and not (j["kind"] == "images" and len(self.images) >= ENOUGH_IMAGES)]

    def _next(self):
        """A page nobody is on, or one whose session has sat on it for 6 s (a captcha)."""
        now = time.monotonic()
        job = next((j for j in self._left() if now - j["since"] > 6), None)
        if job:
            job["since"] = now
        return job

    async def _worker(self, pw, proxied):
        while self._left() and not self.capped:
            if self.sessions >= self.max_sessions:
                return
            self.sessions += 1
            region = REGIONS[(self.sessions - 1) % len(REGIONS)]
            s = None
            try:
                s = await self._open(pw, proxied, region)
                if s is None:
                    return
                work = asyncio.ensure_future(self._pages(s))
                over = asyncio.ensure_future(s.over.wait())
                try:
                    await asyncio.wait({work, over}, return_when=asyncio.FIRST_COMPLETED)
                    if s.over.is_set():
                        self.capped = "proxy bytes"
                    else:
                        work.result()
                finally:
                    work.cancel()
                    over.cancel()
            except Exception as e:
                self.seen[type(e).__name__] += 1
            finally:
                if s:                                   # a task of its own: cancelling this worker must not cut it
                    self.closers.append(asyncio.create_task(self._close(s)))

    async def _pages(self, s):
        while self._left() and not self.capped:
            if s.rid and s.live + PAGE_MAX > s.stop:
                self.capped = "proxy bytes"
                return
            job = self._next()
            if not job:
                await asyncio.sleep(0.3)
                continue
            if not self._may_load():
                return
            q = job["q"]
            if job["kind"] == "web":                    # like cse_search_wide: known sites out, new ones up
                q = " ".join([q] + [f"-site:{d}" for d in dict.fromkeys(
                    registrable_domain(r["site"] or r["link"]) for rows in self.web_pages for r in rows
                    if r["site"] or r["host"])][:MAX_EXCLUDE])
            params = {"q": q, "safe": "off", "hl": "en", **({"tbm": "isch"} if job["kind"] == "images" else {})}
            kind, page = await s.load("https://www.google.com/search?" + urlencode(params),
                                      _env("GOOGLE_BB_WALL_SECONDS", 15))
            if job["done"]:
                continue
            if kind in WALLS:
                self.seen[kind + " wall"] += 1
                job["since"] = 0.0
                return                                  # this session is burnt; another one takes the page
            if kind == "results":
                kind = self._keep(job["kind"], page)
            job["done"] = True                          # last: with no page left, the sessions are closed
            self.seen[{"none": "no results", "shell": "no results"}.get(kind, kind)] += 1

    def _keep(self, kind, page):
        if kind == "images":
            rows, have = parse_images(page), {r["image"] for r in self.images}
            fresh = [r for r in rows if r["image"] not in have]
            self.images += fresh
            if fresh and self.on_images:
                self.on_images(fresh)
        else:
            rows = parse_web(page)
            self.web_pages.append(rows)
            self.total = self.total or _total(page)
        return "results" if rows else "results page without readable rows"

    def _may_load(self):
        """Counts one page load against the scan's and the day's cap."""
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if self.pages >= _env("GOOGLE_BB_PAGES", 12):
            self.capped = "pages per scan"
            return False
        try:
            with _locked(os.path.join(self.dir, LOADS), {}) as d:
                n = d.get(day, 0)
                if n < _env("GOOGLE_BB_DAILY", 500):
                    d.clear()
                    d[day] = n + 1
                    self.pages += 1
                    return True
        except (OSError, ValueError, AttributeError, TypeError):
            pass                                        # an unreadable counter is a full one
        self.capped = "page loads per day"
        return False

    # ── session lifecycle: every id in `open` is released on every path ──────
    async def _open(self, pw, proxied, region):
        rid = stop = None
        if proxied:
            got = await asyncio.to_thread(self.ledger.reserve, self.names)
            if not got:
                self.sessions -= 1
                self.capped = "no proxy budget left for this client"
                return None
            rid, stop = got
        d = await asyncio.to_thread(self._create, rid, region)
        s = _Session(d["id"], rid, stop)
        try:
            await s.attach(pw, d["connectUrl"])
        except BaseException:
            self.closers.append(asyncio.create_task(self._close(s)))
            raise
        return s

    def _create(self, rid, region):
        """Runs in a thread, which a cancelled scan does not stop: a session that arrives too late goes right back."""
        body = {"projectId": _keys()[1], "region": region, "timeout": SESSION_S,
                "browserSettings": {"solveCaptchas": True, "recordSession": False, "logSession": False}}
        if rid:
            body["proxies"] = [{"type": "browserbase", "domainPattern": r"(^|\.)google\.com$"}]
        try:
            d = _rest("POST", "/sessions", body)
        except urllib.error.HTTPError:
            if rid:
                self.ledger.settle(rid, 0, 0)           # refused: nothing was opened
            raise
        with self.lock:
            self.open.add(d["id"])
        if self.closing:
            self._release(d["id"])
            if rid:
                self.ledger.settle(rid, 0, 0)
        return d

    def _release(self, sid):
        for _ in range(2):
            with contextlib.suppress(Exception):
                _rest("POST", f"/sessions/{sid}", {"projectId": _keys()[1], "status": "REQUEST_RELEASE"}, 6)
                with self.lock:
                    self.open.discard(sid)
                return

    def _billed(self, s):
        """-> proxyBytes, None when Browserbase does not say. It shows 0 for a while after the release, so a number
        below the bytes we saw arrive (`got`) is not the final one."""
        for _ in range(12 if s.live else 0):
            with contextlib.suppress(Exception):
                n = _rest("GET", f"/sessions/{s.id}", timeout=5)["proxyBytes"]
                if n and n >= s.got:
                    return n
            time.sleep(1)
        return None if s.live else 0

    async def _close(self, s):
        for stop in ("Page.stopLoading", "Page.close") if s.rid else ():
            with contextlib.suppress(Exception):        # cuts the download also when the release below fails; going
                await asyncio.wait_for(s.cdp.send(stop), 1)     # "offline" does not in new Chromes, it ends the throttle
        await asyncio.to_thread(self._release, s.id)
        self.browser_s += time.monotonic() - s.t0
        if s.rid:
            billed = await asyncio.to_thread(self._billed, s)
            # a page cut short: what Chrome had fetched and not reported is what MARGIN is for, not a count that ran low
            counted = s.live + (MARGIN if self.capped else 0)
            await asyncio.to_thread(self.ledger.settle, s.rid, counted, billed)
            self.proxy_bytes += s.live if billed is None else billed
            self.log(f"proxied session closed: {s.live} bytes counted, "
                     + ("bill unknown, its whole allowance is charged" if billed is None else f"{billed} billed"))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(s.browser.close(), 2)

    def _killed(self, *_):
        """SIGTERM (scan cancelled): SIGKILL follows in 2 s. A proxied reservation stays charged in full."""
        ts = [threading.Thread(target=self._release, args=(i,), daemon=True) for i in list(self.open)]
        for t in ts:
            t.start()
        end = time.monotonic() + 1.5
        for t in ts:
            t.join(max(0, end - time.monotonic()))
        os._exit(143)


if __name__ == "__main__":
    if sys.argv[1:2] != ["init"] or len(sys.argv) != 3:
        raise SystemExit("usage: google_browser.py init <data dir>   (creates the proxy ledger, once per volume)")
    init_ledger(sys.argv[2])
