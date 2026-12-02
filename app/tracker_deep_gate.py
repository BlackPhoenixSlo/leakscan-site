"""Deep lane gate (tracker_deep): the stricter check a registry_crawl hit passes before tracker_judge.admit_hit. Pure.

A hit is an href read out of a body the lane fetched (or a fetched page's final URL after redirects), never a URL the lane
built from a template (`generated`). Its identity needle (tracker_judge.needles' handle / strong aliases / socials, letters
and digits only) must be a PATH segment's leading token run, optionally after and before id tokens (a token holding a
digit): /models/zane-walker/, /zanewalker-12/, /336063-zanewalker-porn-video.html; only id segments may follow it
(/zane-walker/123, not /zane-walker/submit). Query and fragment never count; a needle in the query, a search, tag or
feed path segment or a paginated URL is an echo / walk page, never a Leak; any other query (?sort=views) is a variant. With the page's body,
it must also answer live with the needle as whole tokens in its title / h1 / og:title."""
import html as _html
import re
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

import tracker_db  # noqa: F401  (tracker_judge -> tracker_db -> tracker_plan -> tracker_judge cycle)
import tracker_judge
import tracker_rules as rules

SEARCH_SEGS = frozenset({"search", "s", "find", "results", "result", "query", "q", "search_v2", "searches"})
LIST_SEGS = frozenset({"tag", "tags", "category", "categories", "hashtag", "hashtags", "rss", "feed", "feeds"})
PAGE_KEYS = frozenset({"page", "p", "pg", "start", "offset", "from"})
MODES = ("exact", "lead", "head", "run")
MODE = "head"
_EXT = re.compile(r"\.(?:s?html?|php|aspx?)$")
_OGT = re.compile(r"""<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']*)["']""", re.I)
_H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")


def _alnum(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def needles(w):
    """watch row -> the needles (handle, strong aliases, Instagram / X), letters and digits only, longest first."""
    out = {_alnum(n) for n in tracker_judge.needles(w)[1]}
    return sorted((n for n in out if len(n) >= tracker_judge.HANDLE_MIN), key=lambda n: (-len(n), n))


def tokens(seg):
    return [t for t in re.split(r"[^a-z0-9]+", _EXT.sub("", unquote(seg).lower())) if t]


def _is_id(t):
    return any(ch.isdigit() for ch in t) and len(t) <= 16


def seg_match(needle, seg, mode=MODE):
    """exact: the whole segment; lead: id tokens, the needle run, id tokens; head: id tokens then the needle run, anything
    after; run: the needle run anywhere. A run may end in digits glued on (zanewalker2)."""
    toks = tokens(seg)
    if mode == "exact":
        return "".join(toks) == needle
    for i in range(len(toks)):
        if mode in ("lead", "head") and i and not _is_id(toks[i - 1]):
            return False
        run = ""
        for j in range(i, len(toks)):
            run += toks[j]
            if not needle.startswith(run) and not run.startswith(needle):
                break
            if run == needle or run.startswith(needle) and run[len(needle):].isdigit():
                if mode != "lead" or all(_is_id(t) for t in toks[j + 1:]):
                    return True
    return False


def paged(url):
    p = urlsplit(url)
    segs = [s.lower() for s in p.path.split("/") if s]
    return any(k.lower() in PAGE_KEYS for k, _ in parse_qsl(p.query)) or any(
        s == "page" and n.isdigit() for s, n in zip(segs, segs[1:]))


def url_gate(url, ns, generated=frozenset(), mode=MODE):
    """-> None when url may be a Leak, else the reason."""
    try:
        p = urlsplit(url)
    except ValueError:
        return "scheme"
    if p.scheme not in ("http", "https") or not p.hostname:
        return "scheme"
    if rules.is_media_url(url):
        return "media"
    if rules.host_class(rules.host_of(url)) == "skip":
        return "skip_host"
    if rules.url_key(url) in generated:
        return "generated"
    query = _alnum(unquote(p.query))
    if any(n in query for n in ns):
        return "query_echo"
    segs = [s for s in p.path.split("/") if s]
    hit = next((k for k, s in enumerate(segs) if any(seg_match(n, s, mode) for n in ns)), None)
    if hit is None:
        return "no_identity"
    if any(s.lower() in SEARCH_SEGS for s in segs[:hit]):
        return "search_path"
    if any(s.lower() in LIST_SEGS for s in segs[:hit]):
        return "tag_path"
    if paged(url):
        return "paged"
    if p.query:
        return "query"
    if not all(_is_id(t) for s in segs[hit + 1:] for t in tokens(s)):
        return "sub_page"
    return None


def page_text(body):
    t = rules.page_title(body)
    h1, og = _H1.search(body or ""), _OGT.search(body or "")
    parts = [t, _TAG.sub(" ", h1.group(1)) if h1 else "", og.group(1) if og else ""]
    return _html.unescape(" ".join(parts))


def content_gate(status, body, ns):
    """-> None when the fetched page is live and names a needle in its title / h1 / og:title, else the reason."""
    avail = rules.status_to_availability(status, body or "")
    if avail != "live":
        return avail
    toks = re.findall(r"[a-z0-9]+", page_text(body).lower())
    return None if any(names(n, toks) for n in ns) else "no_proof"


def names(needle, toks):
    """A run of whole tokens spells the needle, digits allowed after: Zane Walker, zane_walker, zanewalker02 name
    zanewalker; Zane Walkerson does not."""
    for i in range(len(toks)):
        run = ""
        for t in toks[i:]:
            run += t
            if run == needle or run.startswith(needle) and run[len(needle):].isdigit():
                return True
            if not needle.startswith(run):
                break
    return False


def control_url(url, ns, token):
    """url with its identity needle (separators allowed: zane-walker) swapped for token, query dropped -> None when no
    segment names a needle verbatim."""
    p = urlsplit(url)
    segs = p.path.split("/")
    for i, seg in enumerate(segs):
        for n in ns:
            if seg_match(n, seg):
                new = re.sub("[^a-z0-9]*".join(map(re.escape, n)), token, seg, count=1, flags=re.I)
                if new != seg:
                    segs[i] = new
                    return urlunsplit((p.scheme, p.netloc, "/".join(segs), "", ""))
    return None


def echoed(status, body, token):
    """A control fetch that answered live with the nonsense token in its title / h1 / og:title: the host builds a page
    for any term, so its pages prove nothing."""
    return rules.status_to_availability(status, body or "") == "live" and token in _alnum(page_text(body))


def gate(url, ns, generated=frozenset(), status=None, body=None, mode=MODE):
    """url_gate, then content_gate when the page was fetched (status not None)."""
    return url_gate(url, ns, generated, mode) or (content_gate(status, body, ns) if status is not None else None)
