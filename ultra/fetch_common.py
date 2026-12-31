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

import contextlib
import gzip
import json
import os
import re
import sqlite3
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
import zlib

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

_CACHE_TLS = threading.local()


def current_cache_path() -> str:
    p = getattr(_CACHE_TLS, "path", None)
    if p is not None:
        return p
    return os.environ.get("ULTRA_HTTP_CACHE", "")


def _close_tls_conn():
    conn = getattr(_CACHE_TLS, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _CACHE_TLS.conn = None
        _CACHE_TLS.conn_path = ""


@contextlib.contextmanager
def use_cache(path: str):
    prev = getattr(_CACHE_TLS, "path", None)
    _CACHE_TLS.path = path or ""
    try:
        yield
    finally:
        _close_tls_conn()
        _CACHE_TLS.path = prev


def _cache_conn(path: str):
    if not path:
        return None
    if getattr(_CACHE_TLS, "conn", None) is not None and getattr(_CACHE_TLS, "conn_path", "") == path:
        return _CACHE_TLS.conn
    _close_tls_conn()
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS pages ("
        "url TEXT NOT NULL, hdr TEXT NOT NULL, status INTEGER NOT NULL, "
        "final_url TEXT NOT NULL, body BLOB NOT NULL, truncated INTEGER NOT NULL, "
        "PRIMARY KEY (url, hdr))"
    )
    _CACHE_TLS.conn = conn
    _CACHE_TLS.conn_path = path
    return conn


def _hdr_key(extra_headers) -> str:
    if not extra_headers:
        return ""
    return json.dumps(sorted((str(k).lower(), str(v)) for k, v in extra_headers.items()), separators=(",", ":"))


def _cacheable(status: int, body: str) -> bool:
    return status in (200, 404, 410) and not is_blocked(status, body)


def cache_get(url, extra_headers=None, max_bytes=DEFAULT_MAX_BYTES):
    path = current_cache_path()
    if not path:
        return None
    try:
        conn = _cache_conn(path)
        row = conn.execute(
            "SELECT status, final_url, body, truncated FROM pages WHERE url=? AND hdr=?",
            (url, _hdr_key(extra_headers)),
        ).fetchone()
        if row is None:
            return None
        status, final_url, blob, truncated = row
        body = zlib.decompress(blob).decode("utf-8", "replace") if blob else ""
        if truncated and len(body) < max_bytes:
            return None
        return int(status), final_url, body[:max_bytes]
    except Exception:
        return None


def cache_put(url, status, final_url, body, extra_headers=None, max_bytes=DEFAULT_MAX_BYTES, truncated=None):
    path = current_cache_path()
    if not path or not _cacheable(status, body):
        return
    try:
        conn = _cache_conn(path)
        raw = body.encode("utf-8", "replace") if body else b""
        blob = zlib.compress(raw, 1) if raw else b""
        trunc = int(bool(truncated)) if truncated is not None else (1 if len(raw) >= max_bytes else 0)
        conn.execute(
            "INSERT OR REPLACE INTO pages (url, hdr, status, final_url, body, truncated) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (url, _hdr_key(extra_headers), int(status), str(final_url or url), blob, trunc),
        )
    except Exception:
        pass


def http_get(url, timeout=15, extra_headers=None, max_bytes=DEFAULT_MAX_BYTES):
    """GET `url`. Returns ``(status, final_url, body)``.

    ``status`` is 0 for a transport failure (DNS, timeout, reset) — distinct from
    any HTTP status the host actually returned. Never raises.

    Unlike the urllib version this replaces, the body of a NON-200 is kept rather
    than discarded: ``is_blocked`` needs it to tell a bot wall from a plain refusal.
    """
    hit = cache_get(url, extra_headers=extra_headers, max_bytes=max_bytes)
    if hit is not None:
        return hit

    if _curl is not None:
        try:
            r = _curl.get(url, impersonate=IMPERSONATE, timeout=timeout,
                          headers=extra_headers or None, allow_redirects=True,
                          verify=False)
            text = r.text or ""
            trunc = len(text) > max_bytes
            body = text[:max_bytes]
            final_url = str(r.url or url)
            cache_put(url, r.status_code, final_url, body,
                      extra_headers=extra_headers, max_bytes=max_bytes, truncated=trunc)
            return r.status_code, final_url, body
        except Exception:
            return 0, url, ""

    hdrs = dict(HEADERS, **(extra_headers or {}))
    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            raw = r.read(max_bytes + 1)
            trunc = len(raw) > max_bytes
            raw = raw[:max_bytes]
            if r.headers.get("content-encoding") == "gzip":
                raw = gzip.decompress(raw)
                trunc = trunc or len(raw) > max_bytes
                raw = raw[:max_bytes]
            body = raw.decode("utf-8", "replace")
            final_url = r.geturl()
            cache_put(url, r.status, final_url, body,
                      extra_headers=extra_headers, max_bytes=max_bytes, truncated=trunc)
            return r.status, final_url, body
    except urllib.error.HTTPError as e:
        trunc = False
        try:
            raw = e.read(max_bytes + 1)
            trunc = len(raw) > max_bytes
            body = raw[:max_bytes].decode("utf-8", "replace")
        except Exception:
            body = ""
        cache_put(url, e.code, url, body,
                  extra_headers=extra_headers, max_bytes=max_bytes, truncated=trunc)
        return e.code, url, body
    except Exception:
        return 0, url, ""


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
