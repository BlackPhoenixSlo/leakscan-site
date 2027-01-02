"""Rotating pool of our active Webshare ISP proxies for Instagram fetches (HTTP + Browserbase external proxy).

Loads all active `proxy_subtype == "isp"` plans across `WEBSHARE_API_KEY` / `WEBSHARE_API_KEY_<N>` env vars
(or an explicit `WEBSHARE_ISP_KEYS_FILE`), caches the pool in `<state_dir>/pool.json` (0600, 6 h TTL), and
rotates round-robin under an flock with per-IP cooldowns when an IP hits an Instagram login wall or fails.
Credentials are kept only in the 0600 cache and outbound proxy configs; never logged. Stdlib only.
"""
import collections
import contextlib
import fcntl
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://proxy.webshare.io"
POOL_TTL_S = 6 * 3600
COOLDOWN_S = 1800
HTTP_TIMEOUT_S = 20.0
# Route instagram.com HTML/API through Webshare ISP while cdninstagram.com / fbcdn.net go direct ({"type": "none"}).
IG_DOMAIN_PATTERN = r"^(?:[a-zA-Z0-9-]+\.)*instagram\.com$"

_KEY_RE = re.compile(r"^WEBSHARE_API_KEY(?:_([2-9]\d*))?$")


def _flag(name, default="1"):
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "off", "no")


def state_dir():
    raw = os.environ.get("WEBSHARE_ISP_STATE_DIR", "").strip()
    if raw:
        return os.path.expanduser(raw)
    data = os.environ.get("DATA_DIR", "").strip()
    if data:
        return os.path.join(data, "webshare-isp")
    pub_db = os.environ.get("PUBLIC_DB", "").strip()
    if pub_db:
        return os.path.join(os.path.dirname(os.path.abspath(pub_db)), "webshare-isp")
    return os.path.join(tempfile.gettempdir(), "leakscan-webshare-isp")


def _parse_keys_lines(lines):
    found = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        name, sep, value = line.partition("=")
        name, value = name.strip(), value.strip().strip("'\"")
        m = _KEY_RE.match(name)
        if sep and m and value:
            order = int(m.group(1)) if m.group(1) else 1
            found[(order, name)] = (name, value)
    return found


def load_api_keys(keys_file=None):
    """Sorted [(key_name, token), ...] from env vars, then explicit WEBSHARE_ISP_KEYS_FILE if set."""
    found = {}
    for name, value in os.environ.items():
        m = _KEY_RE.match(name)
        val = (value or "").strip().strip("'\"")
        if m and val:
            order = int(m.group(1)) if m.group(1) else 1
            found[(order, name)] = (name, val)
    kf = keys_file if keys_file is not None else os.environ.get("WEBSHARE_ISP_KEYS_FILE", "").strip()
    if kf:
        try:
            with open(os.path.expanduser(kf), encoding="utf-8") as fh:
                for k, v in _parse_keys_lines(fh.read().splitlines()).items():
                    found.setdefault(k, v)
        except OSError:
            pass
    return [found[k] for k in sorted(found)]


def enabled():
    """Fast check (no network): True when feature is enabled and keys (or a cached pool) exist."""
    if not _flag("WEBSHARE_ISP_ENABLED", "1"):
        return False
    if load_api_keys():
        return True
    return os.path.exists(os.path.join(state_dir(), "pool.json"))


def _default_http_get(url, headers):
    req = urllib.request.Request(url, headers={**headers, "User-Agent": "leakscan-webshare-isp"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ws_pages(path, token, http_get, max_pages=20):
    out = []
    nxt = path if path.startswith("http") else API + path
    headers = {"Authorization": f"Token {token}"}
    for _ in range(max_pages):
        body = http_get(nxt, headers)
        if not isinstance(body, dict):
            break
        out.extend(body.get("results") or [])
        nxt = body.get("next")
        if not nxt:
            break
    return out


def _interleave_by_country(rows):
    """Spread countries evenly so consecutive picks / retries land on different geos & subnets."""
    buckets = collections.OrderedDict()
    for r in rows:
        buckets.setdefault(r.get("country") or "?", []).append(r)
    out = []
    while buckets:
        empty = []
        for cc, items in buckets.items():
            out.append(items.pop(0))
            if not items:
                empty.append(cc)
        for cc in empty:
            del buckets[cc]
    return out


def fetch_isp_proxies(keys, http_get=_default_http_get):
    """Fetch every valid active `proxy_subtype == 'isp'` proxy across all Webshare API keys."""
    seen, proxies = set(), []
    for _, token in keys:
        try:
            plans = _ws_pages("/api/v2/subscription/plan/?page_size=100", token, http_get)
        except Exception:
            continue
        for plan in plans:
            if plan.get("status") != "active" or plan.get("proxy_subtype") != "isp":
                continue
            pid = plan.get("id")
            if pid is None:
                continue
            try:
                rows = _ws_pages(f"/api/v2/proxy/list/?mode=direct&plan_id={pid}&page_size=100", token, http_get)
            except Exception:
                continue
            for r in rows:
                if not r.get("valid"):
                    continue
                ip = str(r.get("proxy_address") or "").strip()
                port = r.get("port")
                user = str(r.get("username") or "").strip()
                pw = str(r.get("password") or "").strip()
                if not (ip and port and user and pw):
                    continue
                port_i = int(port)
                key = f"{ip}:{port_i}"
                if key in seen:
                    continue
                seen.add(key)
                proxies.append({
                    "key": key,
                    "ip": ip,
                    "port": port_i,
                    "username": user,
                    "password": pw,
                    "country": str(r.get("country_code") or "?"),
                    "plan_id": pid,
                })
    return _interleave_by_country(proxies)


def safe_tag(proxy):
    """Log-safe identifier (first two octets + port + country; never credentials or full IP)."""
    ip = str((proxy or {}).get("ip") or "")
    parts = ip.split(".")
    masked = f"{parts[0]}.{parts[1]}.x.x" if len(parts) == 4 else "proxy"
    return f"{masked}:{(proxy or {}).get('port')} ({(proxy or {}).get('country') or '?'})"


def proxy_url(proxy):
    user = urllib.parse.quote(str(proxy["username"]), safe="")
    pw = urllib.parse.quote(str(proxy["password"]), safe="")
    return f"http://{user}:{pw}@{proxy['ip']}:{proxy['port']}"


def bb_proxy_rules(proxy, domain_pattern=IG_DOMAIN_PATTERN):
    """Browserbase external proxy rules (never type='browserbase'; proxyBytes == 0)."""
    return [
        {
            "type": "external",
            "server": f"http://{proxy['ip']}:{proxy['port']}",
            "username": proxy["username"],
            "password": proxy["password"],
            "domainPattern": domain_pattern,
        },
        {"type": "none"},
    ]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_open(req, timeout, proxy):
    """Open `req` through `proxy` without following redirects."""
    purl = proxy_url(proxy)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": purl, "https": purl}),
        _NoRedirect,
    )
    return opener.open(req, timeout=timeout)


def _write_private_json(path, payload):
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(parent, 0o700)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    os.replace(tmp, path)


@contextlib.contextmanager
def _state_lock(sdir):
    os.makedirs(sdir, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(sdir, 0o700)
    lock_path = os.path.join(sdir, "lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_pool_locked(sdir, *, force_refresh=False, now=None, http_get=_default_http_get):
    t = time.time() if now is None else now
    pool_path = os.path.join(sdir, "pool.json")
    cached = _read_json(pool_path)
    cached_rows = cached.get("proxies") if isinstance(cached.get("proxies"), list) else []
    fetched_at = float(cached.get("fetched_at") or 0.0)
    if cached_rows and not force_refresh and (t - fetched_at) < POOL_TTL_S:
        return cached_rows
    keys = load_api_keys()
    if not keys:
        return cached_rows
    fresh = fetch_isp_proxies(keys, http_get=http_get)
    if fresh:
        _write_private_json(pool_path, {"fetched_at": t, "proxies": fresh})
        return fresh
    return cached_rows


def load_pool(*, force_refresh=False, now=None, http_get=_default_http_get):
    sdir = state_dir()
    with _state_lock(sdir):
        return _load_pool_locked(sdir, force_refresh=force_refresh, now=now, http_get=http_get)


def next_proxy(*, exclude=None, now=None, http_get=_default_http_get):
    """Round-robin pick across active ISP proxies, skipping cooled-down and excluded keys."""
    if not _flag("WEBSHARE_ISP_ENABLED", "1"):
        return None
    sdir = state_dir()
    skip = set(exclude or ())
    t = time.time() if now is None else now
    with _state_lock(sdir):
        pool = _load_pool_locked(sdir, now=t, http_get=http_get)
        if not pool:
            return None
        cursor_path = os.path.join(sdir, "cursor.json")
        state = _read_json(cursor_path)
        idx = int(state.get("idx") or 0) % len(pool)
        cooldowns = {k: float(v) for k, v in (state.get("cooldowns") or {}).items() if float(v) > t}

        chosen = None
        chosen_pos = None
        for offset in range(len(pool)):
            pos = (idx + offset) % len(pool)
            cand = pool[pos]
            if cand["key"] in skip or cand["key"] in cooldowns:
                continue
            chosen, chosen_pos = cand, pos
            break

        if chosen is None:
            # All cooled down: pick the non-excluded proxy whose cooldown expires soonest.
            fallback = [
                (cooldowns.get(c["key"], 0.0), pos, c)
                for pos, c in enumerate(pool)
                if c["key"] not in skip
            ]
            if not fallback:
                return None
            fallback.sort(key=lambda item: item[0])
            _, chosen_pos, chosen = fallback[0]

        _write_private_json(cursor_path, {"idx": (chosen_pos + 1) % len(pool), "cooldowns": cooldowns})
        return dict(chosen)


def mark_cooldown(key, reason="", *, duration_s=COOLDOWN_S, now=None):
    """Temporarily bench a walled or failing proxy IP."""
    if not key:
        return
    sdir = state_dir()
    t = time.time() if now is None else now
    with _state_lock(sdir):
        cursor_path = os.path.join(sdir, "cursor.json")
        state = _read_json(cursor_path)
        cooldowns = {k: float(v) for k, v in (state.get("cooldowns") or {}).items() if float(v) > t}
        cooldowns[str(key)] = t + max(60.0, float(duration_s))
        _write_private_json(cursor_path, {"idx": int(state.get("idx") or 0), "cooldowns": cooldowns})
