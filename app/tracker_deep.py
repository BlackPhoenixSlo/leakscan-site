"""Nightly deep lane `registry_crawl` (tracker_cli deep; tracker_scheduler spawns it as one niced child in the night window).

Window: TRACKER_DEEP_AT (UTC HH:MM, default 20:00) up to the next TRACKER_DAILY_AT; its night is the UTC day it opened.
TRACKER_DEEP=0 is the kill switch (unset = on). One process (a lock file beside TRACKER_DB), watches one at a time: every
live seeded unpaused watch without a finished deep_runs row for the night, oldest deep run first, each within
TRACKER_DEEP_WATCH_S seconds and the window's end. A watch's deep_runs row is its claim (token); every write rechecks the
token and that the watch is still live in the same transaction, so a purge or a takeover (a row still running past the
lease) wins and the old run drops its results.

Sources, all through tracker_probe's pinned fetcher behind leak_crawler's per-host throttle:
  S2  the watch's listing Leaks (tracker_lanes.is_listing), LISTINGS_MAX a night in rotation, walked PAGES_MAX pages on.
  S3  leakgallery, every night first: its search page's usernames, then each profile's token (APP_TOKEN) and
      api.leakgallery.com pages; a post id in the listing is the post's proof (post pages are Cloudflare-walled to plain
      HTTP).
  S1  every other detection-map host: a search per handle form, the profile template per form (where the template puts
      the name in the path, per spelling: alarah_riesse -> alarah-riesse, alarah_riesse, alarahriesse), the profile cut
      out of the watch's own Leaks on the host (memory), then the result bodies' same-host hrefs; last, on a warm host
      (it yielded or holds a Leak of the watch) once per BLOCK_NIGHTS, the crack <form>-1 / -2 for a form no page of
      the host named.
      Warm hosts go first, least recently walked first (up to YIELD_SHARE of the budget), the rest rotate by cursor
      across nights; a host whose first seed answers blocked is skipped BLOCK_NIGHTS nights (forgotten when the
      transport backend changes), one whose first seed gets no answer is left for the night.
A candidate href passes tracker_deep_gate.url_gate, is fetched once and passes content_gate (that fetch is also its first
live probe), then tracker_judge.admit_hit(source registry_crawl). Before a host's first candidate, one control fetch (the
candidate with the needle swapped for a nonsense token) per host and night: a live page naming the token marks the host
echo (it builds a page for any term) and nothing is admitted from it. Candidates dedupe per watch on the path under the
registrable domain (mirror subdomains) and without a leading locale segment. Caps: a fetch gets FETCH_S, HOST_FETCH_MAX requests and HOST_ADMIT_MAX new
Leaks per host, WATCH_ADMIT_MAX per watch. A response redirected to another registrable domain counts as no answer.
Results of a host and the cursor commit together. The lane_state row reads ok,
or failed when no request got an answer; no lane_day row (a weekly scan's state never depends on it)."""
import collections
import fcntl
import html as _html
import json
import os
import re
import secrets
import string
import time
from datetime import timedelta
from urllib.parse import quote, urljoin, urlsplit

import leak_crawler
import tracker_db as tdb
import tracker_deep_gate as gate
import tracker_judge
import tracker_lanes
import tracker_probe
import tracker_rules as rules
import tracker_view
from tracker_probe import log

LANE = "registry_crawl"
WATCH_S = 200
GAP = 0.4
HOST_FETCH_MAX = 120
HOST_ADMIT_MAX = 100
WATCH_ADMIT_MAX = 200
PAGES_MAX = 3
SEEDS_MAX = 3
MEMORY_MAX = 3
CRACK = ("-1", "-2")
LISTINGS_MAX = 4
LG_PAGES = 10
YIELD_SHARE = 0.6
BLOCK_NIGHTS = 7
BODY_MAX = 2 * 1024 * 1024
FETCH_S = 8.0
LEASE_PAD_S = 600
LG = "leakgallery.com"
LG_API = "https://api.leakgallery.com/profile/{}{}?type=All&sort=MostRecent&tag=0"
LG_API_HOST = "api.leakgallery.com"
LG_HDRS = {"Accept": "application/json", "Origin": "https://leakgallery.com", "Referer": "https://leakgallery.com/"}
_TOKEN = re.compile(r'"APP_TOKEN"\s*:\s*"([^"]+)"')
_HREF = re.compile(r"""\bhref\s*=\s*["']([^"']+)["']""", re.I)
_LOCALE = re.compile(r"[a-z]{2}(?:-[a-z]{2})?")
_LIVE = "SELECT 1 FROM watches WHERE watch_id = ? AND paused = 0 AND deleted_at IS NULL AND seeded_at IS NOT NULL"


def enabled():
    return os.environ.get("TRACKER_DEEP", "1") != "0"


def _int_env(name, default):
    try:
        v = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return v if v > 0 else default


def deep_at():
    try:
        h, m = (int(p) for p in os.environ.get("TRACKER_DEEP_AT", "20:00").split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return 20, 0


def window(now):
    """-> (night, end) while `now` is inside TRACKER_DEEP_AT .. the next TRACKER_DAILY_AT, else None."""
    h, m = deep_at()
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if start > now:
        start -= timedelta(days=1)
    end = tracker_view.due_at(start)
    if end <= start:
        end += timedelta(days=1)
    return (tdb.day(start), end) if now < end else None


def claim(wid, night, lease_s):
    """-> a token when this process now owns wid's row for the night (new, or still running past lease_s), else None."""
    token, now = secrets.token_hex(8), tdb.now_dt()
    with tdb.db() as c:
        c.execute("BEGIN IMMEDIATE")
        if not c.execute(_LIVE, (wid,)).fetchone():
            return None
        got = c.execute("INSERT OR IGNORE INTO deep_runs (watch_id, night, token, started_at) VALUES (?,?,?,?)",
                        (wid, night, token, tdb.fmt(now))).rowcount or \
            c.execute("UPDATE deep_runs SET token = ?, started_at = ? WHERE watch_id = ? AND night = ? AND "
                      "status = 'running' AND started_at < ?",
                      (token, tdb.fmt(now), wid, night, tdb.fmt(now - timedelta(seconds=lease_s)))).rowcount
    return token if got else None


def owned(c, wid, night, token):
    return c.execute("SELECT 1 FROM deep_runs d JOIN watches w ON w.watch_id = d.watch_id WHERE d.watch_id = ? AND "
                     "d.night = ? AND d.token = ? AND d.status = 'running' AND w.paused = 0 AND w.deleted_at IS NULL",
                     (wid, night, token)).fetchone() is not None


def running(wid, night):
    with tdb.db() as c:
        return c.execute("SELECT 1 FROM deep_runs WHERE watch_id = ? AND night = ? AND status = 'running'",
                         (wid, night)).fetchone() is not None


def lease_s():
    return _int_env("TRACKER_DEEP_WATCH_S", WATCH_S) + LEASE_PAD_S


def due(night, watch_ids=None):
    some = f"AND w.watch_id IN ({','.join('?' * len(watch_ids))}) " if watch_ids else ""
    with tdb.db() as c:
        return [r[0] for r in c.execute(
            "SELECT w.watch_id FROM watches w LEFT JOIN (SELECT watch_id, MAX(started_at) AS last FROM deep_runs GROUP "
            "BY watch_id) d ON d.watch_id = w.watch_id WHERE w.paused = 0 AND w.deleted_at IS NULL AND w.seeded_at IS "
            "NOT NULL AND NOT EXISTS (SELECT 1 FROM deep_runs r WHERE r.watch_id = w.watch_id AND r.night = ? AND "
            f"r.status != 'running') {some}ORDER BY d.last IS NOT NULL, d.last, w.created_at, w.watch_id",
            (night, *(watch_ids or ())))]


def transport():
    """-> fn(url, headers) -> (status, body, final url): tracker_probe's fetch seam (pinned Fetcher, stub or override);
    fn.backend names the Fetcher's transport ("seam" for a stub or override)."""
    f = tracker_probe.fetcher(max_body=BODY_MAX, total=FETCH_S)
    fn = (lambda url, headers=None: f.get(url, headers=headers)) if hasattr(f, "get") else \
        (lambda url, headers=None: (*f(url), url))
    fn.backend = getattr(f, "backend", "seam")
    return fn


def forms(w):
    """The handle forms searched: handle, strong aliases (spaces as -), Instagram / X, one per needle, the one with the
    most separators kept (alarah_riesse over alarahriesse) so variants() can spell it every way."""
    raw = [w["username"], *(a for a in json.loads(w["aliases_json"] or "[]") if isinstance(a, str)
                            and tracker_judge.strong_alias(a)), w["instagram"], w["x"]]
    ns, out = set(gate.needles(w)), {}
    for r in raw:
        if isinstance(r, str) and r.strip():
            f = re.sub(r"\s+", "-", r.strip().lstrip("@").lower())
            n = gate._alnum(f)
            if n not in out or len(re.findall(r"[-_]", f)) > len(re.findall(r"[-_]", out[n])):
                out[n] = f
    return [f for n, f in out.items() if n in ns]


def variants(f):
    """alarah_riesse -> alarah-riesse, alarah_riesse, alarahriesse: sites slug a display name with -, the handle as is."""
    return list(dict.fromkeys([f.replace("_", "-"), f, re.sub(r"[-_]", "", f)]))


def _strip_locale(key):
    """url_key (host/path, no scheme) with a leading /de/ or /pt-br/ path segment dropped."""
    host, _, path = key.partition("/")
    first, _, rest = path.partition("/")
    return f"{host}/{rest}" if rest and _LOCALE.fullmatch(first) else key


def _mirror(key):
    """url_key with its host cut to the registrable domain: akazukinbtc.thefap.net/x and condorm.thefap.net/x match."""
    host, _, path = key.partition("/")
    return f"{rules.registrable_domain(host) or host}/{path}"


def _variants(key):
    loc = _strip_locale(key)
    return {key, loc, _mirror(key), _mirror(loc)}


def _bare(host):
    return host.removeprefix("www.")


def _dom(url):
    h = rules.host_of(url)
    return rules.registrable_domain(h) or h


def _host(url):
    return (urlsplit(url).hostname or "").removeprefix("www.")


def hrefs(base, body):
    """Same-host, non-media hrefs of a fetched page, fragment dropped."""
    host, out = _host(base), []
    for h in _HREF.findall(body or ""):
        try:
            u = urljoin(base, _html.unescape(h.strip())).partition("#")[0]
        except ValueError:
            continue
        if u.startswith(("http://", "https://")) and _host(u) == host and not rules.is_media_url(u):
            out.append(u)
    return list(dict.fromkeys(out))


def _base(url):
    p = urlsplit(url)
    return re.sub(r"/page/\d+/?$", "", p.path.rstrip("/"))


class Watch:
    """One watch's deep run; state is per instance, nothing module-global but the per-host throttle."""

    def __init__(self, w, night, token, end, fetch, cursor, first, echo=None):
        self.w, self.wid, self.night, self.token, self.end, self.get = w, w["watch_id"], night, token, end, fetch
        self.ns, self.forms, self.cursor, self.first = gate.needles(w), forms(w), cursor, first
        self.backend = getattr(fetch, "backend", "seam")
        self.hit, self.cracked = collections.defaultdict(set), set()
        self.requests = self.answered = self.queued = self.admitted = 0
        self.lost = False
        self.batch = []
        self.generated, self.seen = set(), set()
        self.host_new = collections.Counter()
        self.echo = {} if echo is None else echo
        with tdb.db() as c:
            self.known = {r[0] for r in c.execute("SELECT url_key FROM leaks WHERE watch_id = ?", (self.wid,))}
        for k in self.known:
            self.seen |= _variants(k)
        self.mine = {_bare(k.partition("/")[0]) for k in self.known}

    def left(self):
        return not self.lost and self.queued < WATCH_ADMIT_MAX and time.monotonic() < self.end

    def fetch(self, url, headers=None):
        leak_crawler._throttle(urlsplit(url).netloc, GAP)
        self.requests += 1
        try:
            st, body, final = self.get(url, headers)
        except Exception:
            st, body, final = 0, "", url
        self.answered += bool(st)
        if final and _dom(final) != _dom(url):
            return 0, "", url
        return st, body or "", final or url

    def made(self, url):
        k = rules.url_key(url)
        self.generated |= {k}
        self.seen |= _variants(k)

    def fresh(self, url):
        v = _variants(rules.url_key(url))
        if v & self.seen:
            return False
        self.seen |= v
        return True

    def is_echo(self, label, url):
        """Once per host and night (shared across watches): url with the needle swapped for a nonsense token; a live
        answer naming the token marks the host echo and nothing is admitted from it."""
        if label not in self.echo:
            tok = "".join(secrets.choice(string.ascii_lowercase) for _ in range(10))
            ctl = gate.control_url(url, self.ns, tok)
            if ctl is None:
                return False
            st, body, _ = self.fetch(ctl)
            self.echo[label] = gate.echoed(st, body, tok)
            if self.echo[label]:
                log(f"tracker deep echo host {label}")
        return self.echo[label]

    def named(self, url):
        segs = [s for s in urlsplit(url).path.split("/") if s]
        return {n for n in self.ns if any(gate.seg_match(n, s) for s in segs)}

    def take(self, label, url, title, live):
        self.hit[label] |= self.named(url)
        if self.host_new[label] >= HOST_ADMIT_MAX or self.queued >= WATCH_ADMIT_MAX:
            return
        self.host_new[label] += 1
        self.queued += 1
        self.batch.append((url, title, live))

    def flush(self):
        """The batch's Leaks, counters and cursor in one transaction, only while the claim and the watch hold."""
        with tdb.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if not owned(c, self.wid, self.night, self.token):
                self.lost, self.batch = True, []
                return False
            at = tdb.now()
            before = c.execute("SELECT COUNT(*) FROM leaks WHERE watch_id = ?", (self.wid,)).fetchone()[0]
            for url, title, live in self.batch:
                if tracker_judge.admit_hit(c, self.w, url, title, LANE, at, self.first) != "leak" or not live:
                    continue
                r = c.execute("SELECT l.leak_id, l.kind, p.* FROM leaks l LEFT JOIN probe_state p ON p.leak_id = "
                              "l.leak_id WHERE l.watch_id = ? AND l.url_key = ?",
                              (self.wid, tracker_judge.leak_key(url))).fetchone()
                if r and r["kind"] == "page":
                    tracker_probe.record(c, r, "live", at)
            self.admitted += c.execute("SELECT COUNT(*) FROM leaks WHERE watch_id = ?", (self.wid,)).fetchone()[0] - before
            c.execute("UPDATE deep_runs SET requests = ?, admitted = ?, cursor_json = ? WHERE watch_id = ? AND night = ? "
                      "AND token = ?", (self.requests, self.admitted, json.dumps(self.cursor, sort_keys=True), self.wid,
                                        self.night, self.token))
        self.known |= {rules.url_key(u) for u, _, _ in self.batch}
        self.batch = []
        return True

    def walk(self, label, seeds, memory=(), crack=()):
        """Fetch seeds (url, needle or None), the watch's own Leak profiles on the host (memory, walked as candidates),
        then same-host candidates (gate-passed hrefs) and their pages; once that runs dry, each crack seed (needle,
        url) whose needle no page of the host has named yet. -> 'blocked' | 'echo' | None; a host whose first seed gets
        no answer is left for the night (memory never decides that)."""
        queue = collections.deque([*((u, "memory", None) for u in memory), *((u, False, n) for u, n in seeds)])
        crack, fetched, pages, first = collections.deque(crack), 0, collections.Counter(), True
        for u, _ in seeds:
            self.made(u)
        while self.left() and fetched < HOST_FETCH_MAX and self.host_new[label] < HOST_ADMIT_MAX:
            if not queue:
                while crack and crack[0][0] in self.hit[label]:
                    crack.popleft()
                if not crack:
                    break
                nd, u = crack.popleft()
                self.made(u)
                self.cracked.add(label)
                queue.append((u, False, nd))
            url, cand, needle = queue.popleft()
            n = self.requests
            if cand and self.is_echo(label, url):
                return "echo"
            st, body, final = self.fetch(url)
            fetched += self.requests - n
            avail = rules.status_to_availability(st, body)
            if first and cand is False:
                if not st:
                    return None
                if avail == "blocked":
                    return "blocked"
                first = False
            if needle and not gate.content_gate(st, body, [needle]):
                self.hit[label].add(needle)
            if cand:
                if (final == url and cand is True or self.fresh(final)) and not gate.gate(final, self.ns, self.generated, st, body):
                    self.take(label, final, rules.page_title(body) or None, True)
            elif final != url and self.fresh(final) and not gate.gate(final, self.ns, self.generated, st, body):
                if self.is_echo(label, final):
                    return "echo"
                self.take(label, final, rules.page_title(body) or None, True)
            if avail != "live":
                continue
            for h in hrefs(final, body):
                why = gate.url_gate(h, self.ns, self.generated)
                if why is None and self.fresh(h):
                    queue.append((h, True, None))
                elif why == "paged" and _base(h) == _base(final) and pages[_base(h)] < PAGES_MAX and self.fresh(h):
                    pages[_base(h)] += 1
                    queue.append((h, False, None))
        return None

    def seeds(self, info, warm=False):
        """-> (seeds, crack): a search per needle, the profile template per form (every spelling where the template
        puts the name in the path), then, on a warm host only, the crack <needle>-1 / -2 for a profile numbered past
        a namesake."""
        pt = leak_crawler.profile_template(info)
        pt = pt if pt and "{name}" in pt else info["check_url"] if info.get("method") == "profile" else None
        search = info["check_url"] if info.get("method") == "search" else (info.get("stages") or {}).get("search")
        fill = lambda t, v: t.replace("{name}", quote(v, safe="._-")).replace("{lang}", "en")
        out = [(fill(search, variants(f)[0]), None) for f in self.forms if search and "{name}" in search]
        if pt:
            spell = variants if "{name}" in urlsplit(pt).path else lambda f: variants(f)[:1]
            out += [(fill(pt, v), gate._alnum(f)) for f in self.forms for v in spell(f)]
        crack = [(gate._alnum(f), fill(pt, variants(f)[0] + sfx)) for f in self.forms for sfx in CRACK] \
            if pt and warm else []
        return list({u: (u, n) for u, n in reversed(out)}.values())[::-1], crack

    def memory(self, dom):
        """The watch's own Leaks on dom, each cut after its needle segment (fapexy.com/alarah-riesse-27/1/ ->
        fapexy.com/alarah-riesse-27/): last night's profiles, walked again for new posts."""
        out = []
        for k in sorted(self.known):
            host, _, path = k.partition("#")[0].partition("?")[0].partition("/")
            if _bare(host) != _bare(dom):
                continue
            segs = [s for s in path.split("/") if s]
            i = next((i for i, s in enumerate(segs) if any(gate.seg_match(n, s) for n in self.ns)), None)
            if i is not None:
                out.append(f"https://{host}/{'/'.join(segs[:i + 1])}/")
        return list(dict.fromkeys(out))[:MEMORY_MAX]

    def leakgallery(self):
        slugs = []
        for f in self.forms[:2]:
            url = f"https://{LG}/search/{quote(f)}"
            self.made(url)
            st, body, _ = self.fetch(url)
            if st == 200:
                found = set()
                leak_crawler._collect_usernames(leak_crawler._ng_state(body), found)
                slugs += [u for u in sorted(found) if any(gate.seg_match(n, u) for n in self.ns)]
            elif rules.status_to_availability(st, body) == "blocked":
                return "blocked"
        for slug in list(dict.fromkeys(slugs))[:SEEDS_MAX]:
            enc = quote(slug, safe="._-")
            self.made(f"https://{LG}/{enc}")
            if not self.left():
                break
            st, html, _ = self.fetch(f"https://{LG}/{enc}")
            tok = _TOKEN.search(html or "") if st == 200 else None
            for page in range(1, LG_PAGES + 1) if tok else ():
                if not self.left() or self.host_new[LG] >= HOST_ADMIT_MAX:
                    break
                st, body, final = self.fetch(LG_API.format(enc, f"/{page}" if page > 1 else ""),
                                             {**LG_HDRS, "X-App-Token": tok.group(1)})
                try:
                    medias = json.loads(body).get("medias") or [] if st == 200 and urlsplit(final).hostname == \
                        LG_API_HOST else []
                except (ValueError, AttributeError):
                    medias = []
                if not medias:
                    break
                for m in medias:
                    url = f"https://{LG}/{enc}/{m.get('id')}" if isinstance(m, dict) and m.get("id") else None
                    if url and gate.url_gate(url, self.ns, self.generated) is None and self.fresh(url):
                        self.take(LG, url, None, False)
        return None

    def listings(self):
        with tdb.db() as c:
            rows = [r[0] for r in c.execute("SELECT url FROM leaks WHERE watch_id = ? AND kind = 'page' ORDER BY "
                                            "created_at, rowid", (self.wid,))]
        names = tracker_judge.needles(self.w)[1]
        rows = [u.partition("#")[0] for u in rows if tracker_lanes.is_listing(u, names)]
        if not rows:
            return
        off = self.cursor.get("s2", 0) % len(rows)
        self.cursor["s2"] = (off + LISTINGS_MAX) % len(rows)
        for u in (rows[off:] + rows[:off])[:LISTINGS_MAX]:
            if not self.left():
                return
            self.walk(rules.registrable_domain(rules.host_of(u)) or rules.host_of(u), [(u, None)])
            self.flush()

    def host(self, dom, info):
        if dom == LG:
            why = self.leakgallery()
        else:
            memory = self.memory(dom)
            warm = _bare(dom) in self.mine or self.cursor.get("yield", {}).get(dom)
            seeds, crack = self.seeds(info, bool(warm) and dom not in self.cursor.get("cracked", {}))
            why = self.walk(dom, seeds, memory, crack)
            if dom in self.cracked:
                self.cursor.setdefault("cracked", {})[dom] = self.night
        if why == "blocked":
            self.cursor.setdefault("blocked", {})[dom] = self.night
        if self.host_new[dom]:
            y = self.cursor.setdefault("yield", {})
            y[dom] = y.get(dom, 0) + self.host_new[dom]
        self.flush()

    def run(self, dmap, budget_s):
        t0, cut = time.monotonic(), tdb.plus(self.night + "T00:00:00Z", days=-BLOCK_NIGHTS)[:10]
        if self.cursor.get("backend") != self.backend:
            self.cursor["blocked"] = {}
        self.cursor["backend"] = self.backend
        blocked = {h for h, n in self.cursor.get("blocked", {}).items() if n > cut}
        for k in ("blocked", "cracked"):
            self.cursor[k] = {h: n for h, n in self.cursor.get(k, {}).items() if n > cut}
        hosts = sorted(d for d, i in dmap.items() if isinstance(i, dict) and i.get("check_url")
                       and i.get("method") in ("profile", "search") and d not in blocked)
        y = self.cursor.get("yield", {})
        last = self.cursor.get("warm", {})
        hot = sorted((h for h in hosts if h != LG and (y.get(h) or _bare(h) in self.mine)),
                     key=lambda h: (last.get(h, ""), -y.get(h, 0), h))
        self.cursor["warm"] = last = {h: n for h, n in last.items() if h in hot}
        rest = [h for h in hosts if h not in hot and h != LG]
        nxt = self.cursor.get("next", "")
        rest = [h for h in rest if h >= nxt] + [h for h in rest if h < nxt]
        self.listings()
        if LG in hosts and self.left():
            self.host(LG, dmap[LG])
        for h in hot:
            if not self.left() or time.monotonic() > t0 + YIELD_SHARE * budget_s:
                break
            self.host(h, dmap[h])
            last[h] = self.night
        for h in rest:
            if not self.left():
                break
            self.host(h, dmap[h])
            i = rest.index(h)
            self.cursor["next"] = rest[i + 1] if i + 1 < len(rest) else ""
        self.flush()


def finish(wid, night, token, status, run, at=None):
    """Close the row and write the lane_state row, only while the claim and the watch hold -> True when written."""
    at = at or tdb.now()
    state = "failed" if status == "failed" else "ok"
    with tdb.db() as c:
        c.execute("BEGIN IMMEDIATE")
        if not owned(c, wid, night, token):
            return False
        c.execute("UPDATE deep_runs SET finished_at = ?, status = ?, requests = ?, admitted = ?, cursor_json = ? WHERE "
                  "watch_id = ? AND night = ? AND token = ?",
                  (at, status, run.requests if run else 0, run.admitted if run else 0,
                   json.dumps(run.cursor if run else {}, sort_keys=True), wid, night, token))
        c.execute("INSERT INTO lane_state (watch_id, lane, state, reason, last_attempt_at, last_success_at, "
                  "next_attempt_on) VALUES (?,?,?,?,?,?,?) ON CONFLICT (watch_id, lane) DO UPDATE SET state = "
                  "excluded.state, reason = excluded.reason, last_attempt_at = excluded.last_attempt_at, last_success_at "
                  "= COALESCE(excluded.last_success_at, lane_state.last_success_at), next_attempt_on = "
                  "excluded.next_attempt_on",
                  (wid, LANE, state, "lane_failed" if state == "failed" else None, at,
                   at if state == "ok" else None, tdb.plus(night + "T00:00:00Z", days=1)[:10]))
    return True


def run_watch(wid, night, token, end, fetch, budget_s, dmap, echo=None):
    with tdb.db() as c:
        w = c.execute("SELECT * FROM watches WHERE watch_id = ?", (wid,)).fetchone()
        prev = c.execute("SELECT cursor_json FROM deep_runs WHERE watch_id = ? AND night < ? ORDER BY night DESC LIMIT 1",
                         (wid, night)).fetchone()
        first = tracker_lanes._first(c, wid, LANE)
    run, status = None, "failed"
    try:
        cursor = json.loads(prev[0]) if prev else {}
        run = Watch(w, night, token, min(end, time.monotonic() + budget_s), fetch, cursor, first, echo)
        run.run(dmap, budget_s)
        status = "failed" if run.requests and not run.answered else "ok"
    except Exception as e:
        log(f"tracker deep watch failed: {type(e).__name__}")
    if run and run.lost:
        return run
    finish(wid, night, token, status, run)
    log(f"tracker deep watch {status} requests={run.requests if run else 0} admitted={run.admitted if run else 0}")
    return run


def run(watch_ids=None, force=False, budget_s=None, fetch=None):
    """The night's pass -> counts. force: run now even outside the window (night = today, no window end). incomplete:
    a watch was left for the window's end or held by another claim (a crashed child's, until its lease runs out)."""
    if not enabled():
        return {"off": True}
    tdb.init()
    now = tdb.now_dt()
    win = window(now)
    if not win and not force:
        return {"outside_window": True}
    night, end_dt = win or (tdb.day(now), None)
    lock = open(tdb.path() + ".deep.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return {"locked": True}
    try:
        end = time.monotonic() + ((end_dt - now).total_seconds() if end_dt else 10 ** 9)
        per, fetch = budget_s or _int_env("TRACKER_DEEP_WATCH_S", WATCH_S), fetch or transport()
        log(f"tracker deep backend {getattr(fetch, 'backend', 'seam')}")
        with open(tracker_lanes.MAP_FILE, encoding="utf-8") as fh:
            dmap = json.load(fh)
        out, echo = {"night": night, "watches": 0, "requests": 0, "admitted": 0}, {}
        for wid in due(night, watch_ids):
            if time.monotonic() >= end:
                out["incomplete"] = True
                break
            token = claim(wid, night, per + LEASE_PAD_S)
            if not token:
                out["incomplete"] = out.get("incomplete") or running(wid, night)
                continue
            r = run_watch(wid, night, token, end, fetch, per, dmap, echo)
            out["watches"] += 1
            out["requests"] += r.requests if r else 0
            out["admitted"] += r.admitted if r else 0
        out["echo"] = sorted(h for h, e in echo.items() if e)
        return out
    finally:
        lock.close()
