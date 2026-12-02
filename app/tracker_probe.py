"""Origin probe + Probe state (spec "Daily pass (service)"). Only kind `page` is probed. A url_key is fetched at most
once per UTC day across tenants, passes and restarts: a key some Leak already probed today hands that result to its
other Leaks instead. The fetcher is a seam: fetch(url) -> (status, body text), status 0 = no answer (-> unknown);
set_fetcher() in tests, TRACKER_FETCHER=stub (app/tests/tracker_stub_fetch.py) for the Seam 6 tracer.

Probe state rule (one row per Leak, overwritten; a status event only when origin_status changes):
  dead     consecutive_dead += 1; 0 -> 1 is a first-dead (first_dead += 1, dead_since = now); 2 in a row -> gone.
  live     a live right after a single dead (consecutive_dead == 1) is a flap; clears the streak and dead_since.
  blocked / unknown   change nothing but probes / last_status / last_probe_at (neither break nor extend a streak).
So a flap is a first-dead whose next settled (live | dead) probe is live, and the flap-rate denominator is
first_dead minus the Leaks still at consecutive_dead == 1 (their next settled probe hasn't come)."""
import concurrent.futures as _cf
import functools
import http.client
import ipaddress
import os
import re
import socket
import ssl
import sys
import threading
import time
from urllib.parse import urljoin, urlsplit

import tracker_db as tdb
import tracker_rules as rules

TOTAL_S = 15.0
MAX_REDIRECTS = 5
MAX_BODY = 256 * 1024
PER_HOST = 8
WORKERS = 16
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")
ACCEPT = "text/html,*/*;q=0.8"
_REDIRECTS = (301, 302, 303, 307, 308)
_CHARSET = re.compile(r"charset=[\"']?([\w.:-]+)", re.I)
_LOCK = threading.Lock()
_inflight = set()
_override = None
_NOT_GLOBAL6 = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))


def log(msg):
    """Same shape as public_app._event: no handles, URLs or keys."""
    sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


@functools.lru_cache(maxsize=1)
def _host_ips():
    try:
        return frozenset(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        return frozenset()


def _self_ips():
    return {s.strip() for s in os.environ.get("TRACKER_SELF_IPS", "").split(",") if s.strip()} | _host_ips()


def ip_ok(ip):
    """A public unicast address that isn't one of the service's own (TRACKER_SELF_IPS + this host's names). NAT64,
    6to4 and Teredo addresses are refused: they embed an IPv4 address the check would not see."""
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    a = getattr(a, "ipv4_mapped", None) or a
    if a.version == 6 and any(a in n for n in _NOT_GLOBAL6):
        return False
    return a.is_global and not a.is_multicast and str(a) not in _self_ips()


@functools.lru_cache(maxsize=1)
def _curl():
    """-> (Curl, CurlInfo, CurlOpt, Chrome target, cffi ffi, lib) or None when curl_cffi is missing or can't impersonate. Imported on
    first use, not with this module: curl_cffi's import lists every sys.path dir (test_e2e_reuse's reach check)."""
    try:
        from curl_cffi import Curl, CurlInfo, CurlOpt
        from curl_cffi._wrapper import ffi, lib
        from curl_cffi.requests.impersonate import DEFAULT_CHROME
        c = Curl()
        try:
            if c.impersonate(DEFAULT_CHROME):
                return None
        finally:
            c.close()
        return Curl, CurlInfo, CurlOpt, DEFAULT_CHROME, ffi, lib
    except Exception:
        return None


def backend():
    return "curl_cffi" if _curl() else "stdlib"


def _resolve(host, port):
    return [ai[4][0] for ai in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def _within(fn, left, *args):
    """fn(*args) in a daemon thread, TimeoutError past `left` seconds: getaddrinfo has no timeout of its own."""
    box = []
    t = threading.Thread(target=lambda: box.append(fn(*args)), daemon=True)
    t.start()
    t.join(max(left, 0))
    if not box:
        raise TimeoutError("resolve")
    return box[0]


class _Killable:
    """kill() (the hop's deadline timer) shuts the socket down, so a server dripping bytes can't outlast the deadline.
    Its own reference: http.client drops conn.sock once the response owns the socket."""
    killed, _s = False, None

    def _hold(self, s):
        self._s = s
        if self.killed:
            raise OSError("deadline")
        return s

    def kill(self):
        self.killed = True
        try:
            if self._s:
                self._s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class _HTTP(_Killable, http.client.HTTPConnection):
    def __init__(self, ip, host, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = self._hold(socket.create_connection((self._ip, self.port), self.timeout))


class _HTTPS(_Killable, http.client.HTTPSConnection):
    def __init__(self, ip, host, port, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        sock = self._hold(socket.create_connection((self._ip, self.port), self.timeout))
        self.sock = self._hold(self._context.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False))
        self.sock.do_handshake()


def _connect_to(ip, port):
    """CONNECT_TO entry with empty host and port: every connection goes to the checked address, however libcurl parses
    the URL's host (curl_cffi's setopt takes no slist for it, so _curl builds one)."""
    return f"::{f'[{ip}]' if ':' in ip else ip}:{port}"


class _Capped(Exception):
    pass


class Fetcher:
    """GET over http / https only, <= MAX_REDIRECTS redirects followed by hand, <= MAX_BODY bytes read, TOTAL_S in
    all. Every hop's host is resolved and each address checked (ip_ok) before connecting to the checked address;
    a refused hop, a bad scheme, too many redirects or any error -> (0, ""). Never raises. raw: the body as bytes
    (b"" on a refusal) and `accept` as the Accept header; a body over max_body is a refusal instead of cut.
    backend curl_cffi (default when installed): Chrome's TLS fingerprint and header set, so only Referer, caller
    headers and a non-default Accept are sent; every connect is pinned to the checked address (CURLOPT_CONNECT_TO) and the connected one
    must equal it; no proxy, TLS verified, the decoded body capped."""

    def __init__(self, resolve=_resolve, allow=ip_ok, total=TOTAL_S, max_redirects=MAX_REDIRECTS, max_body=MAX_BODY,
                 raw=False, accept=ACCEPT, backend=None):
        self.resolve, self.allow, self.total = resolve, allow, total
        self.max_redirects, self.max_body, self.raw, self.accept = max_redirects, max_body, raw, accept
        self.backend = "stdlib" if backend == "stdlib" or not _curl() else "curl_cffi"

    def __call__(self, url, referer=None):
        return self.get(url, referer)[:2]

    def get(self, url, referer=None, headers=None):
        """-> (status, body, the final URL after redirects); headers are added to the request's until a redirect leaves
        the origin (scheme, host, port), so a token header never reaches another host or plain http."""
        no = (0, b"" if self.raw else "", url)
        deadline = time.monotonic() + self.total
        hop = self._curl if self.backend == "curl_cffi" else self._stdlib
        try:
            for _ in range(self.max_redirects + 1):
                p = urlsplit(url)
                if p.scheme not in ("http", "https") or not p.hostname:
                    return no
                port = p.port or (443 if p.scheme == "https" else 80)
                ips = _within(self.resolve, deadline - time.monotonic(), p.hostname, port)
                if not ips or not all(self.allow(ip) for ip in ips):
                    return no
                left = deadline - time.monotonic()
                if left <= 0:
                    return no
                extra = {**({"Referer": referer} if referer else {}), **(headers or {})}
                r = hop(url, p, port, ips[0], extra, left, deadline)
                if r is None:
                    return no
                status, loc, body, charset = r
                if status in _REDIRECTS and loc:
                    url = urljoin(url, loc)
                    q = urlsplit(url)
                    if (q.scheme, q.hostname, q.port) != (p.scheme, p.hostname, p.port):
                        headers = None
                    continue
                if len(body) > self.max_body:
                    if self.raw:
                        return no
                    body = body[:self.max_body]
                if self.raw:
                    return status, body, url
                return status, body.decode(charset or "utf-8", "replace"), url
            return no
        except Exception:
            return no

    def _stdlib(self, url, p, port, ip, extra, left, deadline):
        conn = (_HTTPS if p.scheme == "https" else _HTTP)(ip, p.hostname, port, left)
        timer = threading.Timer(left, conn.kill)
        timer.daemon = True
        timer.start()
        try:
            conn.request("GET", (p.path or "/") + (f"?{p.query}" if p.query else ""), headers={
                "User-Agent": UA, "Accept": self.accept, "Accept-Encoding": "identity", **extra})
            r = conn.getresponse()
            if r.status in _REDIRECTS and r.getheader("Location"):
                return r.status, r.getheader("Location"), b"", None
            body = b""
            cap = self.max_body + 1 if self.raw else self.max_body
            while len(body) < cap:
                if time.monotonic() > deadline:
                    return None
                chunk = r.read(min(65536, cap - len(body)))
                if not chunk:
                    break
                body += chunk
            if conn.killed:
                return None
            return r.status, None, body, r.headers.get_content_charset()
        finally:
            timer.cancel()
            conn.close()

    def _curl(self, url, p, port, ip, extra, left, deadline):
        """One hop on a fresh handle: no redirects followed, no env proxy, http / https only, connect pinned to ip."""
        curl, info, opt, target, ffi, lib = _curl()
        c, buf, cap = curl(), bytearray(), self.max_body + 1
        pin = lib.curl_slist_append(ffi.NULL, _connect_to(ip, port).encode())

        def write(chunk):
            buf.extend(chunk[:cap - len(buf)])
            if len(buf) >= cap:
                raise _Capped
            return len(chunk)

        hdrs = {**({"Accept": self.accept} if self.accept != ACCEPT else {}), **extra}
        try:
            c.setopt(opt.ACCEPT_ENCODING, b"gzip, deflate, br")
            if c.impersonate(target):
                return None
            for o, v in ((opt.URL, url), (opt.FOLLOWLOCATION, 0), (opt.PROTOCOLS_STR, "http,https"),
                         (opt.REDIR_PROTOCOLS_STR, "http,https"), (opt.PROXY, ""), (opt.NOPROXY, "*"), (opt.NOSIGNAL, 1),
                         (opt.TIMEOUT_MS, max(1, int(left * 1000))), (opt.WRITEFUNCTION, write)):
                c.setopt(o, v)
            if lib._curl_easy_setopt(c._curl, opt.CONNECT_TO, pin):
                return None
            if hdrs:
                c.setopt(opt.HTTPHEADER, [f"{k}: {v}".encode() for k, v in hdrs.items()])
            try:
                c.perform()
            except Exception:
                if len(buf) < cap:
                    return None
            if time.monotonic() > deadline or ipaddress.ip_address(c.getinfo(info.PRIMARY_IP).decode()) != \
                    ipaddress.ip_address(ip):
                return None
            status = c.getinfo(info.RESPONSE_CODE)
            loc = c.getinfo(info.REDIRECT_URL).decode() if status in _REDIRECTS else None
            m = _CHARSET.search(c.getinfo(info.CONTENT_TYPE).decode("latin-1"))
            return status, loc, bytes(buf), m and m.group(1)
        finally:
            c.close()
            lib.curl_slist_free_all(pin)


def set_fetcher(fn):
    """fn(url) -> (status, body), or None for the default (TRACKER_FETCHER=stub | Fetcher())."""
    global _override
    _override = fn


def fetcher(**bounds):
    """-> the fetch seam: set_fetcher()'s fn, the stub (TRACKER_FETCHER=stub) or Fetcher(**bounds)."""
    if _override:
        return _override
    if os.environ.get("TRACKER_FETCHER") == "stub":
        tests = os.path.join(tdb.HERE, "tests")
        if tests not in sys.path:
            sys.path.insert(0, tests)
        import tracker_stub_fetch
        return tracker_stub_fetch.FETCH
    return Fetcher(**bounds)


def classify(fetch, url):
    if rules.is_media_url(url):
        return "unknown"
    try:
        status, body = fetch(url.partition("#")[0])
    except Exception:
        return "unknown"
    return rules.status_to_availability(status, body)


def step(st, status, at):
    """Pure: probe_state dict + one probe -> (new state, status event data or None). Rule: module docstring."""
    st, ev, old = dict(st), None, st.get("origin_status")
    st.update(probes=st["probes"] + 1, last_probe_at=at, last_status=status)
    if status == "live":
        if st["consecutive_dead"] == 1:
            st["flaps"] += 1
        st.update(consecutive_dead=0, dead_since=None, last_live_at=at)
        if old != "live":
            st["origin_status"], ev = "live", {"from": old, "to": "live", "dead_since": None}
    elif status == "dead":
        st["consecutive_dead"] += 1
        if st["consecutive_dead"] == 1:
            st.update(first_dead=st["first_dead"] + 1, dead_since=at)
        if st["consecutive_dead"] >= 2 and old != "gone":
            st["origin_status"], ev = "gone", {"from": old, "to": "gone", "dead_since": st["dead_since"]}
    return st, ev


_FRESH = {"last_probe_at": None, "last_live_at": None, "consecutive_dead": 0, "last_status": None,
          "origin_status": None, "probes": 0, "first_dead": 0, "flaps": 0, "dead_since": None}
_LIVE_PAGES = ("FROM leaks l JOIN watches w ON w.watch_id = l.watch_id LEFT JOIN probe_state p ON p.leak_id = l.leak_id "
               "WHERE l.kind = 'page' AND w.paused = 0 AND w.deleted_at IS NULL")


def record(c, r, status, at, **extra):
    """One settled result for one Leak: r = a row with its leak_id and probe_state columns (NULL when it has none). Writes
    the new state and, when origin_status changes, the status event (extra merged into its data). -> False, and writes
    nothing, when the Leak was already settled this UTC day."""
    old = {k: r[k] for k in _FRESH} if r["probes"] is not None else dict(_FRESH)
    if (old["last_probe_at"] or "")[:10] == at[:10]:
        return False
    st, ev = step(old, status, at)
    c.execute("INSERT OR REPLACE INTO probe_state (leak_id, " + ", ".join(_FRESH) + ") VALUES (?"
              + ", ?" * len(_FRESH) + ")", (r["leak_id"], *(st[k] for k in _FRESH)))
    if ev:
        tdb.add_event(c, r["leak_id"], "status", {**ev, **extra}, at)
    return True


def apply(key, status, at=None):
    """One probe result -> every probe-able Leak with this url_key not probed this UTC day. -> Leaks updated."""
    at = at or tdb.now()
    with tdb.db() as c:
        return sum(record(c, r, status, at) for r in c.execute(f"SELECT l.leak_id, p.* {_LIVE_PAGES} AND l.url_key = ?",
                                                                 (key,)).fetchall())


def _today_status(c, key, today):
    r = c.execute("SELECT p.last_status FROM leaks l JOIN probe_state p ON p.leak_id = l.leak_id WHERE l.url_key = ? "
                  "AND substr(p.last_probe_at, 1, 10) = ? LIMIT 1", (key, today)).fetchone()
    return r and r[0]


def run(watch_ids=None, confirm=False):
    """Probe every page Leak of these (None: all) unpaused, undeleted watches not probed today -> {keys, fetched, reused}.
    A key in flight in another thread of this process is left to it (it applies to every Leak with the key).
    confirm: only Leaks whose latest settled probe was their first dead one (the dead-streak confirm)."""
    if watch_ids is not None and not watch_ids:
        return {"keys": 0, "fetched": 0, "reused": 0}
    today, ids = tdb.day(), list(watch_ids or ())
    some = f"AND l.watch_id IN ({','.join('?' * len(ids))}) " if ids else ""
    with tdb.db() as c:
        due = {}
        for r in c.execute(f"SELECT l.url_key, l.url {_LIVE_PAGES} {some}"
                           "AND (p.last_probe_at IS NULL OR substr(p.last_probe_at, 1, 10) < ?) "
                           + ("AND p.consecutive_dead = 1 " if confirm else "") + "ORDER BY l.created_at",
                           (*ids, today)):
            due.setdefault(r["url_key"], r["url"])
    reused, todo = 0, {}
    with _LOCK:
        with tdb.db() as c:
            for key, url in due.items():
                if key in _inflight:
                    continue
                done = _today_status(c, key, today)
                if done:
                    reused += 1
                    todo[key] = (url, done)
                else:
                    _inflight.add(key)
                    todo[key] = (url, None)
    for key, (_, done) in todo.items():
        if done:
            apply(key, done)
    fetch, hosts = fetcher(), {}
    fresh = [(k, u) for k, (u, done) in todo.items() if not done]
    for _, u in fresh:
        hosts.setdefault(rules.registrable_domain(u) or u, threading.BoundedSemaphore(PER_HOST))

    def one(item):
        key, url = item
        try:
            with hosts[rules.registrable_domain(url) or url]:
                apply(key, classify(fetch, url))
        finally:
            with _LOCK:
                _inflight.discard(key)

    try:
        with _cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
            list(ex.map(one, fresh))
    finally:
        with _LOCK:
            _inflight.difference_update(k for k, _ in fresh)
    return {"keys": len(due), "fetched": len(fresh), "reused": reused}
