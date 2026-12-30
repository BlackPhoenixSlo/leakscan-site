#!/usr/bin/env python3
"""Gate for site/. Silent + exit 0 when green; prints each problem + exit 1 otherwise.

Checks every HTML file under site/ (except site/showcase/**):
- local href/src/srcset/poster targets exist (pages under site/showcase/ have their own gates in tools/showcase/)
- absolute URLs under SITE_URL resolve to local files too; no leading-slash internal links
- no third-party resource loads (scripts, styles, images, frames, icons)
- no resource load by absolute SITE_URL either: the same files are served from the VPS origin too, where it would be
  a cross-origin request from the Pages copy (404.html inlines its icon instead)
- #fragment links point at an existing id
- <html lang>, viewport meta, <title>, meta description, og:title/description/image, twitter:card
- <title> <= 65 chars, meta description <= 160 chars (longer gets cut in Google results)
- every CTA (<a> with class btn/channel/mobile-cta) to Telegram/WhatsApp prefills a message (text=), mailto has body=
- exactly one <h1>, no duplicate ids, every <img> has alt + width + height
- every <iframe> has a title and tabindex="-1" (keeps the embedded demo's ~35 links out of the landing page's Tab
  order; the link next to it is the keyboard route)
- every JSON-LD block parses; FAQPage Q&A text equals the visible <details> FAQ
- indexable page (no robots noindex) has canonical == SITE_URL + path (and og:url, if present, equal)
- sitemap.xml lists exactly the indexable pages; robots.txt Sitemap line points at it
- robots.txt Disallows no page that carries noindex, showcase/ included (blocked = noindex never read)
- no `{{` in any shipped text file
- every file under site/assets, site/css, site/js is referenced by some page
- every raster (.png/.jpg/.webp) under site/ (except showcase/) is <= RASTER_BUDGET bytes
- every third-party host site/showcase/** loads is in DISCLOSED and privacy.html names it (the homepage iframes the
  demo, so its loads are the landing site's too); privacy.html names no host the demo no longer loads
- every outside host named in site/js/*.js (scan API, deep-scan link, chat links) is named in privacy.html, so moving
  the scan server can't leave the policy pointing at the old one
- privacy.html names the host of SITE_URL and the VPS host the site is served from (SITE_HOST in
  deploy/.env.example), so a host move can't leave the policy naming only the old host
- README.md names every <section id> of index.html as `#id` (its landing-page map can't silently go stale), and
  CREDITS.md names every directory outside showcase/ that ships .jpg/.jpeg/.webp photos or .webm/.mp4/.mov video
- site/pro/index.html equals tools/build_pro.py's output (the landing without video or photo of Jaka)
- index.html states the track-record stat ("570 of the 633") at most once: it sat in the hero proof box and again in
  #why ~1.5 screens later (backlog #6)
"""
import json, pathlib, re, sys
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, unquote

SITE_URL = "https://abolita.com/"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
MUST_BE_REFERENCED = ("assets", "css", "js")
TEXT_EXT = {".html", ".css", ".js", ".xml", ".txt", ".svg", ".json", ".webmanifest"}
RESOURCE_TAGS = {"script", "img", "iframe", "source", "video", "audio", "embed", "object", "track"}
CTA_CLASSES = {"btn", "channel", "mobile-cta"}
CHAT = ("https://t.me/", "https://wa.me/")
RASTER_BUDGET = 100_000   # og-jack.jpg (make_icons.py, JPEG q80) is the biggest
RASTER_EXT = {".png", ".jpg", ".jpeg", ".webp"}
DISCLOSED = {"fonts.googleapis.com": "Google Fonts", "fonts.gstatic.com": "Google Fonts"}  # host -> privacy.html wording
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

problems = []


def bad(msg):
    problems.append(msg)


def shipped(p):
    rel = p.relative_to(SITE).as_posix()
    return not (rel == "showcase" or rel.startswith("showcase/"))


def page_url(rel):
    """site-relative path of a page -> its public URL."""
    if rel == "index.html":
        return SITE_URL
    if rel.endswith("/index.html"):
        return SITE_URL + rel[: -len("index.html")]
    return SITE_URL + rel


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lang = None
        self.refs = []          # (tag, attr, value)
        self.ids = []
        self.h1 = 0
        self.metas = {}
        self.links = []         # (rel, href)
        self.imgs = []
        self.iframes = []
        self.jsonld = []
        self.title = False
        self.title_text = ""
        self.ctas = []          # (class, href)
        self._in_ld = None
        self._faq = []          # [question, answer]
        self._stack = []
        self._cap = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag not in VOID:
            self._stack.append(tag)
        if tag == "html":
            self.lang = a.get("lang")
        if "id" in a:
            self.ids.append(a["id"])
        if tag == "h1":
            self.h1 += 1
        if tag == "title":
            self.title = True
        if tag == "meta":
            key = a.get("name") or a.get("property")
            if key:
                self.metas.setdefault(key, a.get("content", ""))
        if tag == "link":
            self.links.append(((a.get("rel") or "").lower(), a.get("href")))
        if tag == "img":
            self.imgs.append(a)
        if tag == "iframe":
            self.iframes.append(a)
        if tag == "a" and set((a.get("class") or "").split()) & CTA_CLASSES:
            self.ctas.append((a.get("class"), a.get("href") or ""))
        if tag == "script" and a.get("type") == "application/ld+json":
            self._in_ld = []
        if tag == "details":
            self._faq.append(["", ""])
        if tag == "summary" and self._faq:
            self._cap = 0
        if tag == "p" and self._faq and "details" in self._stack and self._cap is None:
            self._cap = 1
        for k in ("href", "src", "poster", "xlink:href"):
            if a.get(k) is not None:
                self.refs.append((tag, k, a[k], (a.get("rel") or "").lower()))
        if a.get("srcset"):
            for part in a["srcset"].split(","):
                if part.strip():
                    self.refs.append((tag, "srcset", part.split()[0], ""))
        if tag == "meta" and (a.get("content") or "").startswith(SITE_URL):
            self.refs.append((tag, "content", a["content"], ""))

    def handle_endtag(self, tag):
        if self._stack and tag in self._stack:
            while self._stack and self._stack.pop() != tag:
                pass
        if tag == "script" and self._in_ld is not None:
            self.jsonld.append("".join(self._in_ld))
            self._in_ld = None
        if tag in ("summary", "p"):
            self._cap = None

    def handle_data(self, data):
        if self._stack and self._stack[-1] == "title":
            self.title_text += data
        if self._in_ld is not None:
            self._in_ld.append(data)
        if self._cap is not None and self._faq:
            self._faq[-1][self._cap] += data

    @property
    def faq(self):
        return [(" ".join(q.split()), " ".join(a.split())) for q, a in self._faq]


def local_target(page_rel, value):
    """Return (site-relative file path or None, fragment) for a local/own-site URL; None if external."""
    if value.startswith(SITE_URL):
        rest = value[len(SITE_URL):]
        base = SITE_URL
        joined = SITE_URL + rest
    else:
        sp = urlsplit(value)
        if sp.scheme or value.startswith("//"):
            return None
        base = page_url(page_rel)
        joined = urljoin(base, value)
    if not joined.startswith(SITE_URL):
        return ("../outside", "")
    sp = urlsplit(joined)
    path = unquote(sp.path)[len(urlsplit(SITE_URL).path):]
    if path == "" or path.endswith("/"):
        path += "index.html"
    return (path, sp.fragment)


def main():
    pages = sorted(p for p in SITE.rglob("*.html") if shipped(p))
    parsed = {}
    for p in pages:
        rel = p.relative_to(SITE).as_posix()
        pg = Page()
        pg.feed(p.read_text(encoding="utf-8"))
        parsed[rel] = pg

    referenced = set()
    for rel, pg in parsed.items():
        if not pg.lang:
            bad(f"{rel}: <html> has no lang attribute")
        if "viewport" not in pg.metas:
            bad(f"{rel}: no viewport meta")
        if not pg.title:
            bad(f"{rel}: no <title>")
        for m in ("description", "og:title", "og:description", "og:image", "twitter:card"):
            if not pg.metas.get(m):
                bad(f"{rel}: missing meta {m}")
        if len(pg.title_text.strip()) > 65:
            bad(f"{rel}: <title> is {len(pg.title_text.strip())} chars (max 65)")
        if len(pg.metas.get("description", "")) > 160:
            bad(f"{rel}: meta description is {len(pg.metas['description'])} chars (max 160)")
        for cls, href in pg.ctas:
            q = urlsplit(href).query
            if href.startswith(CHAT) and "text=" not in q or href.startswith("mailto:") and "body=" not in q:
                bad(f"{rel}: CTA <a class={cls!r}> {href} has no prefilled message")
        if pg.h1 != 1:
            bad(f"{rel}: {pg.h1} <h1> elements (want exactly 1)")
        seen = set()
        for i in pg.ids:
            if i in seen:
                bad(f"{rel}: duplicate id '{i}'")
            seen.add(i)
        for img in pg.imgs:
            for k in ("alt", "width", "height"):
                if k not in img:
                    bad(f"{rel}: <img src={img.get('src')!r}> has no {k}")
        for fr in pg.iframes:
            if not (fr.get("title") or "").strip():
                bad(f"{rel}: <iframe src={fr.get('src')!r}> has no title")
            if fr.get("tabindex") != "-1":
                bad(f"{rel}: <iframe src={fr.get('src')!r}> needs tabindex=\"-1\" (else Tab walks every link inside it)")
        for block in pg.jsonld:
            try:
                data = json.loads(block)
            except ValueError as e:
                bad(f"{rel}: JSON-LD does not parse: {e}")
                continue
            if isinstance(data, dict) and data.get("@type") == "FAQPage":
                ld = [(q["name"], q["acceptedAnswer"]["text"]) for q in data.get("mainEntity", [])]
                if ld != pg.faq:
                    bad(f"{rel}: FAQPage JSON-LD does not match the visible FAQ")

        for tag, attr, value, linkrel in pg.refs:
            v = value.strip()
            if v.startswith(("mailto:", "tel:", "data:")):
                continue
            if v.startswith("/") and not v.startswith("//"):
                bad(f"{rel}: internal link with leading slash: {v}")
                continue
            if v.startswith("#"):
                if v[1:] and v[1:] not in pg.ids:
                    bad(f"{rel}: #{v[1:]} does not match any id")
                continue
            tgt = local_target(rel, v)
            loads = tag in RESOURCE_TAGS or (tag == "link" and linkrel not in ("canonical", "alternate"))
            if tgt is None:
                if loads and attr != "content":
                    bad(f"{rel}: third-party resource <{tag} {attr}={v}>")
                continue
            if loads and v.startswith(SITE_URL):
                bad(f"{rel}: <{tag} {attr}={v}> loads by absolute URL (cross-origin on the VPS host; use a relative path)")
            path, frag = tgt
            f = SITE / path
            if path.startswith("../") or not f.is_file():
                bad(f"{rel}: broken link {attr}={v}")
                continue
            referenced.add(path)
            if frag and path.endswith(".html") and path in parsed and frag not in parsed[path].ids:
                bad(f"{rel}: {v} points at missing id '{frag}'")

    indexable = {rel for rel, pg in parsed.items() if "noindex" not in pg.metas.get("robots", "")}
    for rel in sorted(indexable):
        pg = parsed[rel]
        canon = [h for r, h in pg.links if "canonical" in r.split()]
        want = page_url(rel)
        if canon != [want]:
            bad(f"{rel}: canonical {canon} != [{want}]")
        if pg.metas.get("og:url") and pg.metas["og:url"] != want:
            bad(f"{rel}: og:url {pg.metas['og:url']} != {want}")

    sm = SITE / "sitemap.xml"
    if not sm.is_file():
        bad("sitemap.xml missing")
    else:
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", sm.read_text(encoding="utf-8"))
        want = sorted(page_url(r) for r in indexable)
        if sorted(locs) != want or len(locs) != len(set(locs)):
            bad(f"sitemap.xml lists {sorted(locs)}, want {want}")
    rb = SITE / "robots.txt"
    if not rb.is_file() or f"Sitemap: {SITE_URL}sitemap.xml" not in rb.read_text(encoding="utf-8"):
        bad(f"robots.txt missing or has no 'Sitemap: {SITE_URL}sitemap.xml'")
    else:
        disallow = [ln.split(":", 1)[1].strip() for ln in rb.read_text(encoding="utf-8").splitlines()
                    if ln.split(":", 1)[0].strip().lower() == "disallow"]
        for p in sorted(SITE.rglob("*.html")):
            rel = p.relative_to(SITE).as_posix()
            path = "/" + rel.removesuffix("index.html")
            meta = re.search(r"""<meta\b[^>]*name=["']robots["'][^>]*>""", p.read_text(encoding="utf-8"), re.I)
            hit = [d for d in disallow if d and path.startswith(d)]
            if hit and meta and "noindex" in meta.group(0).lower():
                bad(f"robots.txt 'Disallow: {hit[0]}' blocks noindex page {rel}: crawlers never see its noindex")

    for f in sorted(SITE.rglob("*")):
        if not f.is_file() or not shipped(f):
            continue
        rel = f.relative_to(SITE).as_posix()
        if f.suffix in TEXT_EXT and "{{" in f.read_text(encoding="utf-8", errors="replace"):
            bad(f"{rel}: contains '{{{{'")
        if rel.split("/")[0] in MUST_BE_REFERENCED and rel not in referenced:
            bad(f"{rel}: not referenced by any page")
        if f.suffix.lower() in RASTER_EXT and f.stat().st_size > RASTER_BUDGET:
            bad(f"{rel}: {f.stat().st_size} bytes > {RASTER_BUDGET} (shrink it, see tools/make_icons.py)")

    demo_hosts = set()
    for p in sorted((SITE / "showcase").rglob("*.html")):
        pg = Page()
        pg.feed(p.read_text(encoding="utf-8"))
        for tag, attr, value, linkrel in pg.refs:
            u = urlsplit(value.strip())
            loads = tag in RESOURCE_TAGS or (tag == "link" and linkrel not in ("canonical", "alternate"))
            if loads and attr != "content" and u.scheme in ("http", "https", "") and u.netloc \
                    and not value.strip().startswith(SITE_URL):
                demo_hosts.add(u.netloc)
    privacy = (SITE / "privacy.html").read_text(encoding="utf-8")
    # visible text, for the hosting item: the page's own canonical/og URLs must not count as naming the host
    privacy_text = re.sub(r"<[^>]+>", " ", privacy.split("</head>", 1)[-1])
    for host in sorted(demo_hosts):
        if host not in DISCLOSED:
            bad(f"showcase loads third-party host {host}: disclose it in privacy.html and add it to DISCLOSED")
        elif DISCLOSED[host] not in privacy:
            bad(f"showcase loads {host} but privacy.html does not mention {DISCLOSED[host]!r}")
    for host, words in DISCLOSED.items():
        if host not in demo_hosts and words in privacy and not any(DISCLOSED[h] == words for h in demo_hosts):
            bad(f"privacy.html mentions {words!r} but nothing under showcase/ loads {host} any more")

    site_host = urlsplit(SITE_URL).netloc
    for js in sorted((SITE / "js").glob("*.js")):
        for host in sorted(set(re.findall(r"https?://([A-Za-z0-9.-]+)", js.read_text(encoding="utf-8"))) - {site_host}):
            if host not in privacy:
                bad(f"js/{js.name} talks to {host} but privacy.html does not name it")

    if site_host not in privacy_text:
        bad(f"site's canonical host is {site_host} (SITE_URL) but privacy.html does not name it")
    env = (ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    vps = re.search(r"^SITE_HOST=(\S+)", env, re.M)
    if not vps:
        bad("deploy/.env.example has no SITE_HOST= line: can't check privacy.html names the VPS host")
    elif vps[1] not in privacy_text:
        bad(f"site is served from {vps[1]} but privacy.html does not name it")

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for sid in re.findall(r'<section\b[^>]*\bid="([^"]+)"', (SITE / "index.html").read_text(encoding="utf-8")):
        if f"`#{sid}`" not in readme:
            bad(f"index.html has <section id={sid}> but README.md's landing-page map does not name `#{sid}`")
    stat = (SITE / "index.html").read_text(encoding="utf-8").count("570 of the 633")
    if stat > 1:
        bad(f"index.html states the track-record stat {stat} times: say it once (hero proof box)")
    credits = (ROOT / "CREDITS.md").read_text(encoding="utf-8")
    media_dirs = {f.parent.relative_to(ROOT).as_posix() for f in SITE.rglob("*")
                  if f.suffix.lower() in (".jpg", ".jpeg", ".webp", ".webm", ".mp4", ".mov")
                  and "showcase" not in f.relative_to(SITE).parts}
    for d in sorted(media_dirs):
        if f"`{d}/`" not in credits:
            bad(f"{d}/ ships photos or video but CREDITS.md does not name `{d}/` (say where they come from)")

    for rel in ("index.html", "scan/index.html"):
        txt = (SITE / rel).read_text(encoding="utf-8")
        for m in re.finditer(r'<img\b[^>]*src="(?:\.\./)?(?:assets/jaka\.webp|img/removals/(?:portrait|behind-the-scenes|editorial-0[12]|outdoors|studio-portrait)\.webp)"[^>]*>', txt):
            if "xp-media" in txt[max(0, m.start() - 220):m.start()] or "rd-media" in txt[max(0, m.start() - 80):m.start()]:
                continue
            if "srcset=" not in m.group(0):
                bad(f"{rel}: oversized static image missing srcset: {m.group(0)[:90]}")

    import subprocess
    if subprocess.run([sys.executable, str(ROOT / "tools" / "build_pro.py"), "--check"]).returncode:
        bad("site/pro/index.html is stale (tools/build_pro.py)")

    for p in problems:
        print(p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
