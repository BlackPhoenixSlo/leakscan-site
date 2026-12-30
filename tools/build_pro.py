#!/usr/bin/env python3
"""site/index.html -> site/pro/index.html: the same landing with no video and no photo of Jaka (owner 2026-12-07).
Usage: python3 tools/build_pro.py          writes site/pro/index.html
       python3 tools/build_pro.py --check  exit 1 if it is stale (tools/check.py runs this)
The page sets sessionStorage 'abolita.noface' so js/pip.js keeps the video and the portraits off on pages opened from it.
"""
import pathlib, re, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC, OUT = ROOT / "site" / "index.html", ROOT / "site" / "pro" / "index.html"
SITE_URL = "https://abolita.com/"
OG = SITE_URL + "assets/og-pro.jpg"


def sub1(pat, rep, s, flags=0):
    s2, n = re.subn(pat, rep, s, flags=flags)
    if n == 0:
        sys.exit(f"build_pro: pattern not found in index.html: {pat}")
    return s2


def build():
    s = SRC.read_text(encoding="utf-8")
    s = sub1(r'<link rel="stylesheet" href="css/pip.css">\n', "", s)
    s = sub1(r'<script src="js/pip.js"[^>]*></script>\n', "", s)
    s = sub1(r"<script>\n// Jack's still in the first paint.*?</script>\n", "", s, re.S)
    s = sub1(r'\s*<img src="assets/jaka.webp"[^>]*>', "", s)
    s = sub1(r'\s*<img class="why-portrait"[^>]*>', "", s)
    s = sub1(r'class="why-letter"', 'class="why-letter no-portrait"', s)
    s = s.replace(SITE_URL + "assets/og-jack.jpg", OG)
    s = sub1(r'<meta property="og:image:alt" content="[^"]*">',
             '<meta property="og:image:alt" content="Abolita: leaked content, taken down by a real person.">', s)
    s = sub1(r'<link rel="canonical" href="[^"]*">', '<meta name="robots" content="noindex">', s)
    s = sub1(r'<meta property="og:url" content="[^"]*">', f'<meta property="og:url" content="{SITE_URL}pro/">', s)
    s = sub1(r"<script>document.documentElement.classList.add\('js'\)</script>",
             "<script>document.documentElement.classList.add('js');try{sessionStorage.setItem('abolita.noface','1')}catch(e){}</script>", s)
    # page moves one level down: relative URLs get ../ (fragments, ./, absolute and scheme URLs stay)
    s = re.sub(r'\b(href|src|data-src|poster)="(?![#./]|[a-z]+:)([^"]+)"', r'\1="../\2"', s)
    s = re.sub(r'\bsrcset="([^"]+)"', lambda m: 'srcset="' + ", ".join(
        re.sub(r'^(?![#./]|[a-z]+:)', '../', part.strip()) for part in m.group(1).split(",")
    ) + '"', s)
    if "jaka.webp" in s or "og-jack" in s or "pip.js" in s:
        sys.exit("build_pro: a face / video reference survived")
    return s


def main():
    s = build()
    if "--check" in sys.argv:
        if not OUT.is_file() or OUT.read_text(encoding="utf-8") != s:
            print("site/pro/index.html is stale: run python3 tools/build_pro.py")
            sys.exit(1)
        return
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(s, encoding="utf-8")


if __name__ == "__main__":
    main()
