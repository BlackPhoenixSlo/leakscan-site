"""Guards (NFO): lean SSE snapshot (no 10k-link by_domain dump), /api/domain-links on-demand endpoint, streaming gzip SSE."""
import gzip
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import zlib

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def test_hub_snapshot_caps_by_domain_preview_on_large_report():
    """Fails on main: Hub.snapshot() dumps up to 25 links per top-50 domain (and SSE dumped all 10k links)."""
    L = _load_ultra()
    hub = L.Hub()
    domains = []
    by_dom = {}
    for i in range(80):
        dom = f"site{i + 1:02d}.example"
        links = [{"url": f"https://{dom}/p/{k}", "kind": "page" if k == 0 else "image", "bucket": "LIKELY"}
                 for k in range(200)]
        domains.append({"domain": dom, "n": len(links), "likely": len(links)})
        by_dom[dom] = links
    hub.set_report({
        "likely": 16000, "possible": 0, "total": 16000, "pages": 80, "direct_media": 15920,
        "domains": domains, "by_domain": by_dom, "aliases": ["janedoee"], "phase": "done",
        "cse_sites": [], "top_leaks": [], "google_total": 0, "handle": "janedoee",
        "n_hosting": 80, "n_sites": 80, "quote": 500,
    }, [])

    snap = hub.snapshot()
    assert "assets" not in snap
    assert len(snap["by_domain"]) == 50, f"expected top-50 domain cap, got {len(snap['by_domain'])}"
    assert "site51.example" not in snap["by_domain"]
    total_preview_links = sum(len(v) for v in snap["by_domain"].values())
    assert total_preview_links <= 50 * 4, (
        f"snapshot by_domain dumped {total_preview_links} links (expected <= 200)"
    )
    assert any(x["kind"] == "page" for x in snap["by_domain"]["site50.example"])
    assert any(x["kind"] == "image" for x in snap["by_domain"]["site50.example"])


def test_replay_media_dedupes_size_variants_on_base_image_id():
    """Size variants (-150x150, -300x300, -600x600) must dedupe on _base_image_id so all 2,000 slots hold unique photos."""
    L = _load_ultra()
    domains = []
    by_dom = {}
    for i in range(1, 61):
        dom = f"site{i:02d}.example"
        links = []
        for p in range(40):
            for suf in ("-150x150.jpg", "-300x300.jpg", "-600x600.jpg", ".jpg"):
                links.append({"url": f"https://{dom}/media/photo-{p:03d}{suf}", "kind": "image", "bucket": "LIKELY"})
        domains.append({"domain": dom, "n": len(links), "likely": len(links)})
        by_dom[dom] = links

    items = L._replay_media_items(by_dom, domains, limit=2000)
    assert len(items) == 2000, f"expected 2000 items, got {len(items)}"
    base_ids = {L._base_image_id(u) for _, u in items}
    assert len(base_ids) == 2000, f"size variants collapsed to {len(base_ids)} unique base images (want 2000)"
    per_dom = {}
    for dom, _ in items:
        per_dom[dom] = per_dom.get(dom, 0) + 1
    assert len(per_dom) == 60 and min(per_dom.values()) >= 12


def test_preview_by_domain_preserves_order_and_first_non_page_link():
    """_preview_by_domain must keep original order and include the first non-page link (e.g. video before image)."""
    L = _load_ultra()
    by_dom = {
        "vidfirst.example": [
            {"url": "https://vidfirst.example/page/0", "kind": "page", "bucket": "LIKELY"},
            {"url": "https://vidfirst.example/page/1", "kind": "page", "bucket": "LIKELY"},
            {"url": "https://vidfirst.example/page/2", "kind": "page", "bucket": "LIKELY"},
            {"url": "https://vidfirst.example/v/clip.mp4", "kind": "video", "bucket": "LIKELY"},
            {"url": "https://vidfirst.example/m/pic.jpg", "kind": "image", "bucket": "LIKELY"},
            {"url": "https://vidfirst.example/m/pic2.jpg", "kind": "image", "bucket": "LIKELY"},
        ],
        "pagesonly.example": [
            {"url": f"https://pagesonly.example/p/{k}", "kind": "page", "bucket": "LIKELY"} for k in range(6)
        ],
    }
    domains = [
        {"domain": "vidfirst.example", "n": 6, "likely": 6},
        {"domain": "pagesonly.example", "n": 6, "likely": 6},
    ]
    prev = L._preview_by_domain(by_dom, domains)
    vf = prev["vidfirst.example"]
    assert [x["url"] for x in vf] == [
        "https://vidfirst.example/page/0",
        "https://vidfirst.example/page/1",
        "https://vidfirst.example/v/clip.mp4",
        "https://vidfirst.example/m/pic.jpg",
    ], f"wrong preview order/selection: {vf}"
    # topLinks picks first kind != 'page' -> must be the video, matching main
    first_non_page = next((x for x in vf if x["kind"] != "page"), vf[0])
    assert first_non_page["url"] == "https://vidfirst.example/v/clip.mp4"
    assert [x["url"] for x in prev["pagesonly.example"]] == [
        f"https://pagesonly.example/p/{k}" for k in range(4)
    ]


def test_domain_links_and_replay_media_survive_malformed_export(tmp_path):
    """Malformed metadata.jsonl must not crash /api/domain-links or /api/replay-media."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    exdir = root / "exports" / "webscans" / "webscan_bad_latest"
    exdir.mkdir(parents=True, exist_ok=True)
    (exdir / "metadata.jsonl").write_text("[1, 2, 3]\n", encoding="utf-8")
    (root / "webscans" / "webscan_bad.mega.json").write_text("[]", encoding="utf-8")
    (root / ".live_sessions" / "badRep00001.json").write_text(
        json.dumps({"slug": "badRep00001", "handle": "janedoee", "prefix": "webscans/webscan_bad"}),
        encoding="utf-8",
    )

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        with urllib.request.urlopen(f"{base}/api/domain-links?job=badRep00001&d=site01.example", timeout=5) as r:
            assert r.status == 200
            assert json.loads(r.read())["links"] == []
        with urllib.request.urlopen(f"{base}/api/replay-media?job=badRep00001", timeout=5) as r:
            assert r.status == 200
            assert json.loads(r.read())["images"] == []
    finally:
        proc.kill()
        proc.wait()


def test_domain_links_endpoint_and_gzip_sse(tmp_path):
    """Fails on main: /api/domain-links returns 404 and /api/stream ignores Accept-Encoding: gzip."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root / "fixtures" / "demo.crawl.json", root / "webscans" / "webscan_demo.crawl.json")
    (root / "webscans" / "webscan_demo.mega.json").write_text(
        json.dumps([{"url": "https://leakshaven.example/?id=pack-1", "title": "democreator pack",
                     "size": 1_500_000_000, "videos": 3, "images": 12, "posted": "2026-12-01",
                     "site": "leakshaven.example"}]),
        encoding="utf-8",
    )
    (root / ".live_sessions" / "demoReport01.json").write_text(
        json.dumps({"slug": "demoReport01", "handle": "democreator", "prefix": "webscans/webscan_demo"}),
        encoding="utf-8",
    )

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.05)

        # 1) /api/domain-links returns full link list for leaks-a.example (30 links in demo fixture), gzipped
        req = urllib.request.Request(
            f"{base}/api/domain-links?job=demoReport01&d=leaks-a.example",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
        data = json.loads(raw)
        assert data["domain"] == "leaks-a.example"
        assert len(data["links"]) == 30, f"expected 30 links for leaks-a.example, got {len(data['links'])}"

        # 2) /api/stream supports streaming gzip with Z_SYNC_FLUSH and splits snapshot + assets events
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            s.sendall(
                b"GET /api/stream?job=demoReport01 HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\nAccept-Encoding: gzip\r\nConnection: close\r\n\r\n"
            )
            buf = b""
            hdr_raw = b""
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            decoded = b""
            deadline = time.monotonic() + 5.0
            while decoded.count(b"\n\n") < 2 and time.monotonic() < deadline:
                rdy, _, _ = select.select([s], [], [], 0.2)
                if not rdy:
                    continue
                chunk = s.recv(65536)
                if not chunk:
                    break
                if not hdr_raw:
                    buf += chunk
                    if b"\r\n\r\n" in buf:
                        hdr_raw, rest = buf.split(b"\r\n\r\n", 1)
                        assert b"content-encoding: gzip" in hdr_raw.lower(), f"SSE not gzipped: {hdr_raw!r}"
                        if rest:
                            decoded += decomp.decompress(rest)
                else:
                    decoded += decomp.decompress(chunk)
            frames = [f for f in decoded.decode("utf-8", "replace").split("\n\n") if f.strip()]
            assert len(frames) >= 2, f"expected snapshot + assets frames, got {frames!r}"
            assert frames[0].startswith("event: snapshot"), f"unexpected 1st frame: {frames[0][:120]!r}"
            snap_payload = json.loads(frames[0].split("data: ", 1)[1])
            assert "assets" not in snap_payload, "first SSE snapshot must stay lean (no embedded assets)"
            assert snap_payload.get("assets_streamed") is True
            assert len(snap_payload["report"].get("mega") or []) == 1
            assert snap_payload["report"]["mega"][0]["url"] == "https://leakshaven.example/?id=pack-1"
            assert frames[1].startswith("event: assets"), f"unexpected 2nd frame: {frames[1][:120]!r}"
        finally:
            s.close()

        # 3) /api/domain-links serves Mega pack links on demand too
        mdata = json.loads(urllib.request.urlopen(
            f"{base}/api/domain-links?job=demoReport01&d=leakshaven.example", timeout=5,
        ).read())
        assert [x["url"] for x in mdata["links"]] == ["https://leakshaven.example/?id=pack-1"]
    finally:
        proc.kill()
        proc.wait()


def test_replay_media_endpoint_and_two_event_sse_with_assets(tmp_path):
    """/api/replay-media serves gzipped up-to-2000 balanced image URLs across 60 sites; SSE splits lean snapshot and assets."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    (root / "webscans").mkdir(parents=True, exist_ok=True)
    (root / ".live_sessions").mkdir(parents=True, exist_ok=True)
    rec = [
        {
            "domain": f"site{i:02d}.example",
            "pages": [f"https://site{i:02d}.example/janedoee/post/{p}/" for p in range(10)],
            "media": [f"https://site{i:02d}.example/media/janedoee-{i:02d}-{m:04d}.jpg" for m in range(156)],
        }
        for i in range(1, 61)
    ]
    (root / "webscans" / "webscan_whale.crawl.json").write_text(json.dumps(rec), encoding="utf-8")
    (root / "webscans" / "webscan_whale.mega.json").write_text("[]", encoding="utf-8")
    (root / "webscans" / "webscan_whale.cse.json").write_text(
        json.dumps({"img_meta": [{"src": "data:image/png;base64," + ("A" * 2000), "host": "site01.example"}]}),
        encoding="utf-8",
    )
    (root / ".live_sessions" / "whaleRep0001.json").write_text(
        json.dumps({"slug": "whaleRep0001", "handle": "janedoee", "prefix": "webscans/webscan_whale"}),
        encoding="utf-8",
    )

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "HOST": "127.0.0.1", "PORT": str(port), "SCAN_ENABLED": "0"}
    proc = subprocess.Popen(
        [sys.executable, "live_stream_site.py", "--no-open"],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.05)

        req = urllib.request.Request(
            f"{base}/api/replay-media?job=whaleRep0001",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.headers.get("Content-Encoding") == "gzip", "/api/replay-media must gzip"
            raw_gz = resp.read()
        data = json.loads(gzip.decompress(raw_gz))
        imgs = data["images"]
        assert len(imgs) == 2000, f"expected 2000 replay images, got {len(imgs)}"
        by_dom = {}
        for dom, url in imgs:
            by_dom.setdefault(dom, []).append(url)
        assert len(by_dom) == 60, f"expected all 60 sites represented, got {len(by_dom)}"
        assert min(len(v) for v in by_dom.values()) >= 12, "every site must have >= 12 images for per-domain panels"
    finally:
        proc.kill()
        proc.wait()


def test_render_groups_is_lazy_on_toggle():
    """Fails on main: renderGroups eagerly renders up to 800 <li> elements per collapsed domain."""
    src = open(os.path.join(ULTRA, "live_stream_site.py"), encoding="utf-8").read()
    m = re.search(r"function renderGroups\([^)]*\)\{(.*?)\n\}", src, re.S)
    assert m, "renderGroups not found"
    body = m.group(1)
    assert "/api/domain-links" in src, "page must fetch /api/domain-links on demand"
    assert "addEventListener('toggle'" in body, "renderGroups must populate domain links lazily on <details> toggle"
    assert "shortUrl" not in body, "renderGroups must not eagerly build link <li> HTML for collapsed domains"


_JS_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/<script>\n([\s\S]*?)\n<\/script>/);
if (!m) process.exit(2);

function makeEl(tag) {
  const cls = new Set();
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    dataset: {},
    attrs: {},
    style: {},
    children: [],
    parentNode: null,
    open: false,
    hidden: false,
    scrollLeft: 0,
    _html: '',
    _text: '',
    _listeners: {},
    get className() { return [...cls].join(' '); },
    set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(c => cls.add(c)); },
    get childElementCount() { return this.children.length; },
    get childNodes() { return this.children; },
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children[0] || null; },
    get lastElementChild() { return this.children[this.children.length - 1] || null; },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k.startsWith('data-')) this.dataset[k.slice(5)] = String(v); },
    getAttribute(k) { return k === 'href' && this.href != null ? this.href : this.attrs[k]; },
    appendChild(c) {
      if (c && c._isFrag) { c.children.slice().forEach(x => this.appendChild(x)); c.children.length = 0; return c; }
      c.parentNode = this; this.children.push(c); return c;
    },
    prepend(c) { c.parentNode = this; this.children.unshift(c); return c; },
    insertBefore(c, ref) {
      c.parentNode = this;
      const i = ref ? this.children.indexOf(ref) : -1;
      if (i >= 0) this.children.splice(i, 0, c); else this.children.unshift(c);
      return c;
    },
    insertAdjacentHTML() {},
    removeChild(c) { this.children = this.children.filter(x => x !== c); c.parentNode = null; },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); },
    fire(ev) { (this._listeners[ev] || []).forEach(fn => fn()); },
    closest() { return null; },
    classList: {
      add(...a) { a.forEach(x => cls.add(x)); },
      remove(...a) { a.forEach(x => cls.delete(x)); },
      toggle(x, f) { if (f === undefined) { if (cls.has(x)) cls.delete(x); else cls.add(x); } else if (f) cls.add(x); else cls.delete(x); },
      contains(x) { return cls.has(x); },
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      if (sel === 'a') {
        const out = [];
        const walk = n => { (n.children || []).forEach(c => { if (c.tagName === 'A') out.push(c); walk(c); }); };
        walk(this); return out;
      }
      if (sel === 'li[data-status]') return this.children.filter(c => c.tagName === 'LI' && 'status' in c.dataset);
      if (sel === '[data-ul]') return this._ulEl ? [this._ulEl] : [];
      if (sel === '[data-n]') return [this._nEl || (this._nEl = makeEl('span'))];
      if (sel.startsWith('details[data-dom="')) {
        const dom = sel.slice('details[data-dom="'.length, -2);
        return this.children.filter(c => c.attrs['data-dom'] === dom);
      }
      if (sel.startsWith('li[data-dom="')) {
        const dom = sel.slice('li[data-dom="'.length, -2);
        return this.children.filter(c => c.attrs['data-dom'] === dom);
      }
      if (sel === '.gspanel') return this.children.filter(c => c.classList.contains('gspanel'));
      if (sel === '.gspanel:not(.cseshot)') return this.children.filter(c => c.classList.contains('gspanel') && !c.classList.contains('cseshot'));
      if (sel === '.gspanel[data-host]') return this.children.filter(c => c.classList.contains('gspanel') && c.attrs['data-host']);
      if (sel.startsWith('.gspanel[data-host="')) {
        const h = sel.slice('.gspanel[data-host="'.length, -2);
        return this.children.filter(c => c.attrs['data-host'] === h);
      }
      if (sel.startsWith('.gspanel[data-cse="')) {
        const k = sel.slice('.gspanel[data-cse="'.length, -2);
        return this.children.filter(c => c.attrs['data-cse'] === k);
      }
      if (sel === '.bt>i') return [this._btI || (this._btI = makeEl('i'))];
      if (sel === '.fill') return [this._fill || (this._fill = makeEl('span'))];
      if (sel === '.bv') return [this._bv || (this._bv = makeEl('span'))];
      if (sel === '.bv b') return [{ textContent: (this._bv && this._bv.innerHTML.match(/<b>([^<]+)/) || ['','0'])[1] }];
      if (sel === '.wtile') return this.children.filter(c => c.classList.contains('wtile'));
      if (sel === '.wallempty') return this.children.filter(c => c.classList.contains('wallempty'));
      return [];
    },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      this.children.length = 0;
      const um = this._html.match(/<ul data-ul>([\s\S]*?)<\/ul>/);
      if (um) {
        this._nEl = makeEl('span');
        this._ulEl = makeEl('ul');
        this._ulEl.innerHTML = um[1];
      }
      if (this._html.includes('data-status')) {
        const li = makeEl('li'); li.className = 'mut'; li.setAttribute('data-status', '');
        li.textContent = this._html.replace(/<[^>]+>/g, '');
        this.appendChild(li);
      }
      if (this._html.includes('class="gspanel')) {
        const p = makeEl('div'); p.className = 'gspanel gsmob';
        this.appendChild(p);
      }
    },
    get textContent() { return this._text || this.children.map(c => c.textContent).join(''); },
    set textContent(v) { this._text = String(v); },
  };
  return el;
}

function boot(pathname, fetchImpl) {
  const byId = {};
  const ids = ['groups', 'toplist', 'toppill', 'bars', 'chips', 'h_leaks', 'h_sites', 's_total',
    's_likely', 's_sites', 's_dm', 's_quote', 'band_price', 's_monthly', 's_sites_s',
    'band_total', 'band_totaltx', 'linkpill', 'dompill', 'linkcount', 'subline', 'feed',
    'gsearchsec', 'gstrip', 'gslead', 'galsosec', 'galead', 'gsites', 'gtop', 'shotgrid',
    'shotpill', 'siteshotgrids', 'herofaces', 'livewall', 'wallcount', 'mile', 'reveal',
    'copyall', 'cardbtn', 'cardclose', 'cardpop', 'mailbtn', 'mailto', 'mailmsg', 'sharebtn',
    'exportdl', 'exportdiff', 'dlall', 'dldiff', 'exportload', 'exportcopy', 'exportbox',
    'exportpill', 'cmdcopy', 'scancmdpre', 'scancmd', 'csend', 'cin', 'askform', 'askinput',
    'askans', 'newscanbtn', 'scanhandle', 'scanaliases', 'optnocse', 'optnovar', 'scancancel',
    'scango', 'sessionssec', 'sesslist', 'sesspill', 'progwrap', 'progsteps', 'progtx',
    'statusbadge', 'live', 'livetx', 'foot', 'dmrow', 'clog', 'qr', 'toast', 'wallsub', 'gcard', 'chatsec', 'askbar',
    'megasec', 'megapill', 'megalist'];
  ids.forEach(id => { byId[id] = makeEl('div'); });
  const timers = [];
  let esInst = null;
  function FakeES(u) { this.url = u; this._ls = {}; esInst = this; }
  FakeES.prototype.addEventListener = function(ev, fn) { (this._ls[ev] = this._ls[ev] || []).push(fn); };
  FakeES.prototype.fire = function(ev, data) { (this._ls[ev] || []).forEach(fn => fn({ data: typeof data === 'string' ? data : JSON.stringify(data) })); };
  FakeES.prototype.close = function() {};
  const ctx = {
    URL, URLSearchParams, Set, Map, Math, Date, JSON, Object, Array, String, Number, RegExp, Error, Promise,
    encodeURIComponent, decodeURIComponent,
    CSS: { escape: s => s },
    performance: { now: () => 0 },
    requestAnimationFrame: fn => { timers.push({ fn, ms: 0, cleared: false }); return timers.length; },
    setTimeout: (fn, ms) => { timers.push({ fn, ms: ms || 0, cleared: false }); return timers.length; },
    clearTimeout: id => { if (id && timers[id - 1]) timers[id - 1].cleared = true; },
    setInterval: () => 0,
    clearInterval: () => {},
    addEventListener: () => {},
    location: { origin: 'http://127.0.0.1:8090', pathname: pathname || '/s/whaleRep0001', search: '' },
    history: { pushState: () => {} },
    navigator: { clipboard: { writeText: () => Promise.resolve() } },
    EventSource: FakeES,
    Image: function() { return makeEl('img'); },
    fetch: (u) => fetchImpl(u),
    document: {
      getElementById: id => byId[id] || (byId[id] = makeEl('div')),
      createElement: tag => makeEl(tag),
      createDocumentFragment: () => ({ _isFrag: true, children: [], get childNodes() { return this.children; }, appendChild(c) { this.children.push(c); return c; } }),
      addEventListener: () => {},
      body: makeEl('body'),
      querySelectorAll: () => [],
    },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(m[1], ctx);
  const flushTimers = (maxMs) => {
    let ran = true;
    while (ran) {
      ran = false;
      for (const t of timers.slice()) {
        if (!t.cleared && (maxMs == null || t.ms <= maxMs)) {
          t.cleared = true; ran = true; t.fn();
        }
      }
    }
  };
  return { ctx, byId, timers, flushTimers, getES: () => esInst };
}
"""


def _run_node(js_body: str):
    node = shutil.which("node")
    assert node, "node is required to execute page JS tests"
    res = subprocess.run(
        [node, "-e", _JS_HARNESS + "\n" + js_body, os.path.join(ULTRA, "live_stream_site.py")],
        capture_output=True, text=True, timeout=15,
    )
    assert res.returncode == 0, f"JS test failed (rc={res.returncode}):\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"


def test_replay_media_pool_size_and_site_panels_guard():
    """Replay waits for /api/replay-media + assets, exposes full 2000-image pool, and builds 18 per-domain panels."""
    _run_node(r"""
const replayImages = [];
const domains = [];
const preview = {};
for (let i = 1; i <= 60; i++) {
  const dom = `site${String(i).padStart(2, '0')}.example`;
  domains.push({ domain: dom, n: 166, likely: 166 });
  preview[dom] = [
    { url: `https://${dom}/p/0`, kind: 'page', bucket: 'LIKELY' },
    { url: `https://${dom}/m/0.jpg`, kind: 'image', bucket: 'LIKELY' },
    { url: `https://${dom}/m/1.jpg`, kind: 'image', bucket: 'LIKELY' },
    { url: `https://${dom}/m/2.jpg`, kind: 'image', bucket: 'LIKELY' },
  ];
}
for (let pass = 0; pass < 3 && replayImages.length < 2000; pass++) {
  for (let i = 1; i <= 60 && replayImages.length < 2000; i++) {
    const dom = `site${String(i).padStart(2, '0')}.example`;
    for (let k = 0; k < 12 && replayImages.length < 2000; k++) {
      replayImages.push([dom, `https://${dom}/m/${pass * 12 + k}.jpg`]);
    }
  }
}

let resolveReplay = null;
const fetches = [];
const { ctx, byId, flushTimers, getES } = boot('/s/whaleRep0001', (u) => {
  fetches.push(u);
  if (u.startsWith('/api/replay-media')) {
    return new Promise(res => { resolveReplay = () => res({ ok: true, status: 200, json: () => Promise.resolve({ images: replayImages }) }); });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
});

const es = getES();
es.fire('snapshot', {
  seq: 1, total: 9960, pages: 600, domain_count: 60, mode: 'report', status: 'done', done: true,
  assets_streamed: true, asset_counts: { gallery: 0, cse: 0, grids: 0, linkcards: 0, gimages: 2 },
  report: { total: 9960, likely: 9960, possible: 0, pages: 600, direct_media: 9360, domains, aliases: ['janedoee'], phase: 'done', cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 500 },
  by_domain: preview, recent: [], scan: { running: false, lines: [] }, dm: {},
});
flushTimers(0);

// Assets arrive before /api/replay-media finishes -> maybeReplay must wait (must NOT start prematurely with 4-link preview)
es.fire('assets', {
  gallery: [], cse: [], grids: [], linkcards: [],
  gimages: [{ src: 'data:image/png;base64,AAA', host: 'site01.example' }, { src: 'data:image/png;base64,BBB', host: 'site02.example' }],
});
flushTimers(0);

if (vm.runInContext('_replayed', ctx) !== '') {
  console.error('maybeReplay started before /api/replay-media arrived!');
  process.exit(1);
}
if (!fetches.some(u => u.startsWith('/api/replay-media'))) {
  console.error('/api/replay-media was not fetched after snapshot');
  process.exit(1);
}
if (fetches.some(u => u.startsWith('/api/assets'))) {
  console.error('duplicate /api/assets fetch fired despite assets_streamed:true');
  process.exit(1);
}

let verified = false;
process.on('beforeExit', () => { if (!verified) { console.error('async check did not complete'); process.exit(1); } });
resolveReplay();
Promise.resolve().then(() => Promise.resolve()).then(() => {
  const pool = ctx.replayPool();
  if (pool.length < 2000) {
    console.error('replayPool too small after /api/replay-media:', pool.length);
    process.exit(1);
  }
  if (vm.runInContext('_replayed', ctx) === '') {
    console.error('maybeReplay did not start after /api/replay-media arrived');
    process.exit(1);
  }
  // Simulate crawled images loading into _ssPool and building site panels
  pool.forEach(ev => {
    if (!ev.imgsrc) ctx.feedSiteShot({ src: '/media?u=' + encodeURIComponent(ev.url), host: ev.domain, page: ev.url });
  });
  ctx.renderSiteShotGrids();
  flushTimers(0);
  const panels = byId.siteshotgrids.querySelectorAll('.gspanel[data-host]').length;
  if (panels !== 18) {
    console.error('expected 18 per-domain site panels, got', panels);
    process.exit(1);
  }
  verified = true;
}).catch(err => { console.error(err); process.exit(1); });
""")


def test_open_group_appends_in_place_without_loading_flash_and_single_inflight():
    """Open group shows loading... only when empty, appends new links in place, and keeps <=1 request in flight."""
    _run_node(r"""
const mk = (n) => Array.from({ length: n }, (_, i) => ({ url: `https://site01.example/m/${i}.jpg`, kind: 'image', bucket: 'LIKELY' }));
let inflight = 0, maxInflight = 0, totalFetches = 0;
const resolvers = [];
const { ctx, byId } = boot('/s/liveRep00001', (u) => {
  if (u.startsWith('/api/domain-links')) {
    totalFetches++; inflight++; maxInflight = Math.max(maxInflight, inflight);
    return new Promise(res => resolvers.push((links) => { inflight--; res({ ok: true, status: 200, json: () => Promise.resolve({ domain: 'site01.example', links }) }); }));
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
});

const rep = (n) => ({
  total: n, likely: n, possible: 0, pages: 0, direct_media: n,
  domains: [{ domain: 'site01.example', n }], aliases: ['janedoee'], phase: 'scanning',
  cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
});
ctx.applyReport(rep(10), { 'site01.example': mk(4) });
const det = byId.groups.querySelector('details[data-dom="site01.example"]');
const ul = det._ulEl;
det.open = true; det.fire('toggle');
if (!ul.textContent.includes('loading')) { console.error('initial empty open did not show loading'); process.exit(1); }

let verified = false;
process.on('beforeExit', () => { if (!verified) { console.error('async check did not complete'); process.exit(1); } });

// First fetch resolves with 10 links
resolvers.shift()(mk(10));
Promise.resolve().then(() => Promise.resolve()).then(() => {
  const initialNodes = ul.children.slice();
  if (initialNodes.length !== 10) { console.error('expected 10 links, got', initialNodes.length); process.exit(1); }

  // Count grows 10 -> 12 -> 15 -> 18 while fetch is in flight
  ctx.applyReport(rep(12), { 'site01.example': mk(4) });
  ctx.applyReport(rep(15), { 'site01.example': mk(4) });
  ctx.applyReport(rep(18), { 'site01.example': mk(4) });

  // Must NOT empty list to "loading..." and must have only 1 request in flight
  if (ul.querySelectorAll('a').length !== 10) { console.error('list emptied during refresh:', ul.querySelectorAll('a').length); process.exit(1); }
  if (ul.textContent.includes('loading')) { console.error('loading text shown on non-empty list'); process.exit(1); }
  if (maxInflight !== 1 || resolvers.length !== 1) { console.error('expected 1 inflight request, got', maxInflight, resolvers.length); process.exit(1); }

  // Resolve in-flight fetch (returns 14); coalesced follow-up fires for 18
  resolvers.shift()(mk(14));
  return Promise.resolve().then(() => Promise.resolve()).then(() => {
    if (ul.querySelectorAll('a').length !== 14) { console.error('expected 14 links after append, got', ul.querySelectorAll('a').length); process.exit(1); }
    for (let i = 0; i < 10; i++) {
      if (ul.children[i] !== initialNodes[i]) { console.error('existing li node was recreated at index', i); process.exit(1); }
    }
    if (resolvers.length !== 1) { console.error('expected 1 coalesced follow-up fetch, got', resolvers.length); process.exit(1); }
    resolvers.shift()(mk(18));
    return Promise.resolve().then(() => Promise.resolve()).then(() => {
      if (ul.querySelectorAll('a').length !== 18) { console.error('expected 18 links, got', ul.querySelectorAll('a').length); process.exit(1); }
      for (let i = 0; i < 10; i++) {
        if (ul.children[i] !== initialNodes[i]) { console.error('existing li node recreated on 2nd append at', i); process.exit(1); }
      }
      if (totalFetches !== 3) { console.error('expected 3 total fetches (init + 1 + 1 coalesced), got', totalFetches); process.exit(1); }
      verified = true;
    });
  });
}).catch(err => { console.error(err); process.exit(1); });
""")


def test_load_domain_links_handles_404_json_and_502_abort_with_retry():
    """404 with JSON body must not cache as success; 502/aborted fetch shows retry message and recovers."""
    _run_node(r"""
const mk = (n) => Array.from({ length: n }, (_, i) => ({ url: `https://site01.example/m/${i}.jpg`, kind: 'image', bucket: 'LIKELY' }));
let mode = '404';
let calls = 0;
const { ctx, byId, flushTimers } = boot('/s/whaleRep0001', (u) => {
  if (u.startsWith('/api/domain-links')) {
    calls++;
    if (mode === '404') return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ error: 'unknown job' }) });
    if (mode === '502') return Promise.resolve({ ok: false, status: 502, json: () => Promise.reject(new Error('bad gateway')) });
    if (mode === 'abort') return Promise.reject(new Error('aborted'));
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ domain: 'site01.example', links: mk(mode === 'ok15' ? 15 : 10) }) });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
});

const rep = (n) => ({
  total: n, likely: n, possible: 0, pages: 0, direct_media: n,
  domains: [{ domain: 'site01.example', n }], aliases: ['janedoee'], phase: 'scanning',
  cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
});
ctx.applyReport(rep(10), { 'site01.example': mk(4) });
const det = byId.groups.querySelector('details[data-dom="site01.example"]');
const ul = det._ulEl;

let verified = false;
process.on('beforeExit', () => { if (!verified) { console.error('async check did not complete'); process.exit(1); } });

// 1) 404 with valid JSON body must NOT cache det.dataset.loaded and must show retrying message
det.open = true; det.fire('toggle');
Promise.resolve().then(() => Promise.resolve()).then(() => {
  if (det.dataset.loaded) { console.error('404 JSON response was cached as loaded:', det.dataset.loaded); process.exit(1); }
  if (!ul.textContent.includes("couldn't load all, retrying")) { console.error('missing retry msg after 404:', ul.textContent); process.exit(1); }

  // Retry succeeds with 10 links
  mode = 'ok10';
  flushTimers(5000);
  return Promise.resolve().then(() => Promise.resolve()).then(() => {
    if (det.dataset.loaded !== '10' || ul.querySelectorAll('a').length !== 10) {
      console.error('retry did not recover 10 links:', det.dataset.loaded, ul.querySelectorAll('a').length); process.exit(1);
    }
    if (ul.textContent.includes("couldn't load all")) { console.error('stale error message remained after recovery'); process.exit(1); }

    // 2) Growth triggers fetch that returns 502: keep 10 links, show retrying message
    mode = '502';
    ctx.applyReport(rep(15), { 'site01.example': mk(4) });
    return Promise.resolve().then(() => Promise.resolve()).then(() => {
      if (det.dataset.loaded === '15') { console.error('502 cached as loaded'); process.exit(1); }
      if (ul.querySelectorAll('a').length !== 10) { console.error('502 wiped existing links'); process.exit(1); }
      if (!ul.textContent.includes("couldn't load all, retrying")) { console.error('missing retry msg after 502'); process.exit(1); }

      // 3) Next retry aborts: still keeps 10 links and retrying message
      mode = 'abort';
      flushTimers(5000);
      return Promise.resolve().then(() => Promise.resolve()).then(() => {
        if (ul.querySelectorAll('a').length !== 10) { console.error('abort wiped existing links'); process.exit(1); }
        if (!ul.textContent.includes("couldn't load all, retrying")) { console.error('missing retry msg after abort'); process.exit(1); }

        // 4) Recovery loads all 15 and clears error
        mode = 'ok15';
        flushTimers(5000);
        return Promise.resolve().then(() => Promise.resolve()).then(() => {
          if (det.dataset.loaded !== '15' || ul.querySelectorAll('a').length !== 15) {
            console.error('final retry did not load 15 links:', det.dataset.loaded, ul.querySelectorAll('a').length); process.exit(1);
          }
          if (ul.textContent.includes("couldn't load all")) { console.error('error msg remained after final recovery'); process.exit(1); }
          verified = true;
        });
      });
    });
  });
}).catch(err => { console.error(err); process.exit(1); });
""")


def test_mega_section_renders_in_running_and_finished_reports():
    """Mega folders render in both running (scanning) and finished (done) reports through lean snapshots."""
    _run_node(r"""
const pack = { url: 'https://leakshaven.example/?id=p1', title: 'janedoee pack', size: 2e9, videos: 5, images: 10, posted: '2026-12-01', site: 'leakshaven.example' };
const { ctx, byId } = boot('/s/megaRep00001', () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) }));
const mkRep = (phase) => ({
  total: 1, likely: 1, possible: 0, pages: 1, direct_media: 0,
  domains: [{ domain: 'leakshaven.example', n: 1, likely: 1 }],
  aliases: ['janedoee'], phase, cse_sites: [], top_leaks: [], google_total: 0, handle: 'janedoee', quote: 250,
  mega: [pack],
});
const prev = { 'leakshaven.example': [{ url: pack.url, kind: 'page', bucket: 'LIKELY' }] };

ctx.applyReport(mkRep('scanning'), prev);
if (byId.megasec.hidden !== false || !byId.megalist.innerHTML.includes(pack.url) || byId.megapill.textContent !== '1 folder') {
  console.error('mega section failed during scanning:', byId.megasec.hidden, byId.megapill.textContent, byId.megalist.innerHTML);
  process.exit(1);
}

ctx.applyReport(mkRep('done'), prev);
if (byId.megasec.hidden !== false || !byId.megalist.innerHTML.includes(pack.url)) {
  console.error('mega section failed on done report:', byId.megasec.hidden, byId.megalist.innerHTML);
  process.exit(1);
}
""")
