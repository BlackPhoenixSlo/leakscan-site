"""One HTTP transport for every scanner in this tree, and one answer to "did the
host refuse us, or did it answer?".

WHY THIS EXISTS (appDMCA #34)
-----------------------------
Every scanner here used to define its own ``fetch()`` over ``urllib.request`` — a
Chrome user-agent string on top of Python's TLS. That is fine from the operator's
residential IP and expensive from a datacenter one. Measured over the 375-domain
detection map (appDMCA #31), same URLs, same UA:

    Mac (residential)  plain urllib    8/375 domains blocked      77/20343 leaks (0%)
    VPS (datacenter)   plain urllib   45/375 domains blocked    6677/20343 leaks (33%)
    VPS (datacenter)   curl_cffi      24/375 domains blocked     110/20343 leaks (1%)

A third of the corpus, recovered by changing nothing but the TLS handshake —
picazor.com (2549 leaks), fapeza.com (1628), fapexy.com (1177), wildskirts.com
(477), leakedmodels.com (263), fapello.com (225) among them. Cloudflare is
fingerprinting the JA3, not reading the User-Agent header.

``deploy/vps/deploy_stream.sh`` ships this tree to the VPS, so the datacenter row
is the one that describes production.

IMPERSONATION IS THE POINT
--------------------------
``curl_cffi`` works by reproducing Chrome's TLS/JA3 fingerprint AND its exact
header set and ordering. Passing a hand-rolled header dict alongside
``impersonate=`` overwrites that ordering and gives the fingerprint away, which is
the whole thing we are paying for. So ``http_get`` sends only the *extra* headers a
caller genuinely needs (e.g. ``accept: application/json``) and lets curl_cffi own
the rest. The stdlib fallback, which has no fingerprint to protect, sends the full
``HEADERS`` dict as before.

The fallback is deliberate but must not be silent: if ``curl_cffi`` is missing, the
process is back to the 33%-blocked path. Check ``BACKEND`` and say so.
"""
from __future__ import annotations

import gzip
import http.client
import os
import re
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# ── transport ────────────────────────────────────────────────────────────────
try:
    from curl_cffi import requests as _curl
    BACKEND = "curl_cffi"
except Exception:                     # not installed — degrade, loudly at the caller
    _curl = None
    BACKEND = "urllib"

IMPERSONATE = "chrome"

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")

# Used verbatim by the stdlib fallback; curl_cffi supplies its own (see module note).
HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "accept-encoding": "identity",
    "user-agent": UA,
}

DEFAULT_MAX_BYTES = 900_000
_PROXY_ENV_VARS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
_POOL_MAX_PER_THREAD = 16
_POOL_IDLE_TTL = 10.0
_CROSS_HOST_STRIP_HDRS = frozenset({"authorization", "cookie", "proxy-authorization", "origin", "referer"})
_KEEPALIVE_TIMEOUT_RE = re.compile(r"\btimeout\s*=\s*(\d+(?:\.\d+)?)", re.I)
_KEEPALIVE_MAX_RE = re.compile(r"\bmax\s*=\s*(\d+)", re.I)
_TLS = threading.local()


class _ConnPool:
    """Thread-local HTTP/1.1 connection pool keyed strictly by (scheme, host, port).

    Stores only raw transport connections + idle deadlines (no cookies or headers).
    Closes all pooled sockets automatically when the owning worker thread exits.
    """

    def __init__(self):
        self._entries = {}

    def get(self, key):
        entry = self._entries.get(key)
        if entry is None:
            return None
        conn, expires_at = entry
        if time.monotonic() >= expires_at or _socket_has_stale_data(conn):
            self.close(key)
            return None
        return conn

    def put(self, key, conn, expires_at):
        prev = self._entries.get(key)
        if prev is not None and prev[0] is not conn:
            try:
                prev[0].close()
            except Exception:
                pass
        elif prev is None and len(self._entries) >= _POOL_MAX_PER_THREAD:
            self.close(next(iter(self._entries)))
        self._entries[key] = (conn, expires_at)

    def close(self, key):
        entry = self._entries.pop(key, None)
        if entry is not None:
            try:
                entry[0].close()
            except Exception:
                pass

    def close_all(self):
        for key in list(self._entries):
            self.close(key)

    def __len__(self):
        return len(self._entries)

    def __del__(self):
        self.close_all()


def _has_proxy_env():
    return any(os.environ.get(k) for k in _PROXY_ENV_VARS)


def _conn_pool():
    pool = getattr(_TLS, "pool", None)
    if pool is None:
        pool = _ConnPool()
        _TLS.pool = pool
    return pool


def close_pool():
    pool = getattr(_TLS, "pool", None)
    if pool is not None:
        pool.close_all()


def _open_conn(scheme, host, port, timeout):
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=CTX)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _enable_nodelay(conn):
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


def _ack_now(conn):
    # Linux arms a 40ms delayed-ACK timer after reading HTTP/1.1 headers on a reused keep-alive
    # socket, stalling any server that writes headers and body in separate sends (Nagle + Delayed ACK).
    qa = getattr(socket, "TCP_QUICKACK", None)
    sock = getattr(conn, "sock", None)
    if qa is not None and sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, qa, 1)
        except OSError:
            pass


def _socket_has_stale_data(conn):
    sock = getattr(conn, "sock", None)
    if sock is None:
        return True
    pending = getattr(sock, "pending", None)
    if callable(pending):
        try:
            if pending() > 0:
                return True
        except OSError:
            return True
    try:
        r, _, x = select.select([sock], [], [sock], 0)
        return bool(r or x)
    except (OSError, ValueError):
        return True


def _next_idle_expiry(resp):
    ka = resp.getheader("keep-alive") or ""
    if ka:
        m_max = _KEEPALIVE_MAX_RE.search(ka)
        if m_max and int(m_max.group(1)) <= 1:
            return None
        m_to = _KEEPALIVE_TIMEOUT_RE.search(ka)
        if m_to:
            ttl = min(_POOL_IDLE_TTL, float(m_to.group(1)) - 0.5)
            return (time.monotonic() + ttl) if ttl > 0.0 else None
    return time.monotonic() + _POOL_IDLE_TTL


def _http_get_keepalive(url, timeout, hdrs, max_bytes, max_redirects=6):
    pool = _conn_pool()
    cur_url = url
    orig_sp = urllib.parse.urlsplit(url)
    orig_origin = (orig_sp.scheme.lower(), (orig_sp.hostname or "").lower(),
                   orig_sp.port or (443 if orig_sp.scheme.lower() == "https" else 80))
    base_hdrs = {k: v for k, v in hdrs.items() if k.lower() != "host"}
    base_hdrs.setdefault("Connection", "keep-alive")
    for _hop in range(max_redirects + 1):
        sp = urllib.parse.urlsplit(cur_url)
        scheme = sp.scheme.lower()
        if scheme not in ("http", "https") or not sp.hostname:
            return None
        port = sp.port or (443 if scheme == "https" else 80)
        key = (scheme, sp.hostname.lower(), port)
        path_q = (sp.path or "/") + (f"?{sp.query}" if sp.query else "")
        if key == orig_origin:
            req_hdrs = base_hdrs
        else:
            req_hdrs = {k: v for k, v in base_hdrs.items() if k.lower() not in _CROSS_HOST_STRIP_HDRS}

        resp = None
        conn = None
        for attempt in range(2):
            conn = pool.get(key)
            reused = conn is not None
            if conn is None:
                conn = _open_conn(scheme, sp.hostname, port, timeout)
            else:
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass
            t_req = time.monotonic()
            try:
                conn.request("GET", path_q, headers=req_hdrs)
                if not reused:
                    _enable_nodelay(conn)
                resp = conn.getresponse()
                _ack_now(conn)
                break
            except UnicodeEncodeError:
                pool.close(key)
                if not reused:
                    try:
                        conn.close()
                    except Exception:
                        pass
                return None
            except TimeoutError:
                pool.close(key)
                if not reused:
                    try:
                        conn.close()
                    except Exception:
                        pass
                return 0, cur_url, b""
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError, ssl.SSLEOFError) as exc:
                pool.close(key)
                if not reused:
                    try:
                        conn.close()
                    except Exception:
                        pass
                # Transparently reconnect once if the idle keep-alive socket closed in flight before
                # the server processed our GET; real server resets surface as status=0 for caller backoff.
                if reused and attempt == 0 and (isinstance(exc, BrokenPipeError) or (time.monotonic() - t_req) < 0.025):
                    continue
                return 0, cur_url, b""
            except (http.client.HTTPException, OSError):
                pool.close(key)
                if not reused:
                    try:
                        conn.close()
                    except Exception:
                        pass
                return 0, cur_url, b""

        try:
            raw = resp.read() if max_bytes is None else resp.read(max_bytes)
        except (http.client.HTTPException, OSError):
            pool.close(key)
            try:
                conn.close()
            except Exception:
                pass
            return 0, cur_url, b""

        # Detect mid-response EOF/reset when max_bytes is set: HTTPResponse.read(amt) silently
        # returns partial bytes instead of raising IncompleteRead, leaving resp.length > 0.
        if (not resp.chunked and resp.length is not None and resp.length > 0
                and (max_bytes is None or len(raw) < max_bytes)):
            pool.close(key)
            try:
                conn.close()
            except Exception:
                pass
            return 0, cur_url, b""

        expiry = None if (resp.will_close or not resp.isclosed()) else _next_idle_expiry(resp)
        if expiry is None:
            pool.close(key)
            try:
                conn.close()
            except Exception:
                pass
        else:
            pool.put(key, conn, expiry)

        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.getheader("location")
            if loc:
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue

        if (resp.getheader("content-encoding") or "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        return resp.status, cur_url, raw
    return 0, cur_url, b""


def http_get_bytes(url, timeout=15, extra_headers=None, max_bytes=None):
    """GET raw bytes using keep-alive when direct, falling back to urllib under proxies."""
    hdrs = dict(HEADERS, **(extra_headers or {}))
    if not _has_proxy_env():
        res = _http_get_keepalive(url, timeout, hdrs, max_bytes)
        if res is not None:
            return res
    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            raw = r.read() if max_bytes is None else r.read(max_bytes)
            if r.headers.get("content-encoding") == "gzip":
                raw = gzip.decompress(raw)
            return r.status, r.geturl(), raw
    except urllib.error.HTTPError as e:
        try:
            raw = e.read() if max_bytes is None else e.read(max_bytes)
        except Exception:
            raw = b""
        return e.code, url, raw
    except Exception:
        return 0, url, b""


def http_get(url, timeout=15, extra_headers=None, max_bytes=DEFAULT_MAX_BYTES):
    """GET `url`. Returns ``(status, final_url, body)``.

    ``status`` is 0 for a transport failure (DNS, timeout, reset) — distinct from
    any HTTP status the host actually returned. Never raises.

    Unlike the urllib version this replaces, the body of a NON-200 is kept rather
    than discarded: ``is_blocked`` needs it to tell a bot wall from a plain refusal.
    """
    if _curl is not None:
        try:
            r = _curl.get(url, impersonate=IMPERSONATE, timeout=timeout,
                          headers=extra_headers or None, allow_redirects=True,
                          verify=False)
            body = r.text or ""
            return r.status_code, str(r.url or url), body[:max_bytes]
        except Exception:
            return 0, url, ""

    status, final_url, raw = http_get_bytes(url, timeout=timeout, extra_headers=extra_headers, max_bytes=max_bytes)
    return status, final_url, raw.decode("utf-8", "replace") if raw else ""


# ── blocked vs absent ────────────────────────────────────────────────────────
# The distinction the scanners were missing entirely. A 404, or a 200 reading
# "creator not found", is NOT a block — the host let us in and she simply is not
# there. Collapsing the two is how a blocked domain gets reported to a creator as
# "no leaks found".
#
# Keyed on <title> first (an interstitial always names itself there), backed by
# status. Body markers only corroborate; they are never the case on their own,
# because Cloudflare injects /cdn-cgi/challenge-platform/scripts/jsd/main.js into
# ordinary SUCCESSFUL responses on every proxied site.
CHALLENGE_TITLES = (
    "just a moment",
    "attention required",
    "checking your browser",
    "access denied",
    "ddos-guard",
    "verifying you are human",
    "one moment, please",
    "security check",
    "are you human",
    "bot verification",
)

CHALLENGE_BODY = (
    "cf-browser-verification",
    "_cf_chl_opt",
    "enable javascript and cookies to continue",
    "please wait while we verify",
    "ddos-guard.net",
    "please enable cookies",
)

# A real gallery/search page on these hosts runs well past this; an interstitial
# is a few KB with no grid.
MIN_REAL_PAGE_BYTES = 30_000

BLOCKING_STATUSES = (401, 403, 429, 503)

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def page_title(html):
    m = _TITLE_RE.search(html or "")
    return re.sub(r"\s+", " ", m.group(1)).strip()[:120] if m else ""


def is_blocked(status, body=""):
    """True when the HOST REFUSED US. False when it answered — including 404 and a
    "not found" 200. A transport failure (status 0) is neither: it is a dead
    network, which callers already handle separately."""
    title = page_title(body).lower()
    if title and any(m in title for m in CHALLENGE_TITLES):
        return True
    if status in BLOCKING_STATUSES:
        return True
    if status and 200 <= status < 300:
        low = (body or "").lower()
        return len(body or "") < MIN_REAL_PAGE_BYTES and any(m in low for m in CHALLENGE_BODY)
    return False


def backend_note():
    """One line for a scanner to print at startup. The fallback is the 33%-blocked
    path, so it should never be discovered after the fact from a thin result set."""
    if BACKEND == "curl_cffi":
        return f"fetch backend: curl_cffi (impersonate={IMPERSONATE})"
    return ("fetch backend: urllib FALLBACK — curl_cffi is not installed. From a "
            "datacenter IP this loses ~33% of the corpus to Cloudflare (appDMCA #34). "
            "pip install curl_cffi")
