"""Guard tests (NRT): _stream_new_media caches _wall_keep_media per unchanged domain and skips already-seen URLs."""
import json
import os
import sys

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _load_ultra():
    if ULTRA not in sys.path:
        sys.path.insert(0, ULTRA)
    import live_stream_site as L
    return L


def test_stream_new_media_skips_refiltering_unchanged_domains_and_seen_urls(tmp_path, monkeypatch):
    """Fails on base: _stream_new_media calls _wall_keep_media on every domain and _base_image_id on every seen URL every tick."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))

    L._write_real_aliases("webscans/webscan_wc", ["janedoee"])
    crawl_p = root / "webscans" / "webscan_wc.crawl.json"
    recs = [
        {"domain": f"site{i:02d}.example",
         "media": [f"https://site{i:02d}.example/m/janedoee-{k}.jpg" for k in range(25)],
         "pages": []}
        for i in range(20)
    ]
    crawl_p.write_text(json.dumps(recs), encoding="utf-8")

    hub = L.Hub()
    counts = {"keep": 0, "base_id": 0}
    orig_keep = L._wall_keep_media
    orig_base = L._base_image_id

    def spy_keep(r, toks):
        counts["keep"] += 1
        return orig_keep(r, toks)

    def spy_base(u):
        counts["base_id"] += 1
        return orig_base(u)

    monkeypatch.setattr(L, "_wall_keep_media", spy_keep)
    monkeypatch.setattr(L, "_base_image_id", spy_base)

    # Tick 1: emits 4 per domain * 20 = 80 (out of 500)
    n1 = L._stream_new_media(hub, "webscans/webscan_wc", cap=200, per_domain=4)
    assert n1 == 80
    assert counts["keep"] == 20

    # Tick 2: unchanged crawl, emits next 80 -> 0 new _wall_keep_media calls!
    counts["keep"] = 0
    counts["base_id"] = 0
    n2 = L._stream_new_media(hub, "webscans/webscan_wc", cap=200, per_domain=4)
    assert n2 == 80
    assert counts["keep"] == 0, f"re-filtered {counts['keep']} unchanged domains"
    assert counts["base_id"] <= 100, f"re-hashed already-seen URLs: {counts['base_id']} calls"

    # Tick 3: ONLY site00 grows by 5 URLs -> ONLY site00 re-filtered (1 call, not 20!), and all new URLs still emitted!
    recs[0]["media"].extend([f"https://site00.example/m/janedoee-new-{k}.jpg" for k in range(5)])
    crawl_p.write_text(json.dumps(recs), encoding="utf-8")
    st = os.stat(crawl_p)
    os.utime(crawl_p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    counts["keep"] = 0
    total_emitted = n1 + n2
    for _ in range(10):
        got = L._stream_new_media(hub, "webscans/webscan_wc", cap=200, per_domain=4)
        total_emitted += got
        if got == 0:
            break
    assert counts["keep"] == 1, f"expected only 1 changed domain re-filtered, got {counts['keep']}"
    assert total_emitted == 505, f"expected all 505 unique URLs emitted, got {total_emitted}"
    assert hub.total == 0, f"wall images must not inflate hub.total (count=False): {hub.total}"


def test_cached_wall_filter_never_hides_appended_swapped_or_newly_aliased_images(tmp_path, monkeypatch):
    """After draining a domain, an appended URL, a swapped URL at unchanged length, or a new alias flipping a dropped
    catch-all domain to kept must all be emitted immediately."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))

    pfx = "webscans/webscan_edge"
    L._write_real_aliases(pfx, ["janedoee"])
    crawl_p = root / f"{pfx}.crawl.json"

    def write_crawl(data, bump_s):
        crawl_p.write_text(json.dumps(data), encoding="utf-8")
        st = os.stat(crawl_p)
        os.utime(crawl_p, ns=(st.st_atime_ns, st.st_mtime_ns + bump_s * 1_000_000_000))

    # site01 matches janedoee; site02 has 15 URLs matching only alias 'jdoeex' (dropped until alias added)
    recs = [
        {"domain": "site01.example", "media": [f"https://site01.example/m/janedoee-{i}.jpg" for i in range(6)], "pages": []},
        {"domain": "site02.example", "media": [f"https://site02.example/m/jdoeex-{i}.jpg" for i in range(15)], "pages": []},
    ]
    write_crawl(recs, 1)
    hub = L.Hub()
    while L._stream_new_media(hub, pfx, cap=200, per_domain=4):
        pass
    assert hub.seq == 6

    # 1. Append 1 new image to already-drained site01
    recs[0]["media"].append("https://site01.example/m/janedoee-appended.jpg")
    write_crawl(recs, 2)
    assert L._stream_new_media(hub, pfx, cap=200, per_domain=4) == 1
    assert hub.recent[-1]["url"].endswith("janedoee-appended.jpg")

    # 2. Swap index 0 at unchanged length on already-drained site01
    recs[0]["media"][0] = "https://site01.example/m/janedoee-swapped.jpg"
    write_crawl(recs, 3)
    assert L._stream_new_media(hub, pfx, cap=200, per_domain=4) == 1
    assert hub.recent[-1]["url"].endswith("janedoee-swapped.jpg")

    # 3. Add alias 'jdoeex' mid-scan without changing crawl.json -> previously dropped site02 must now emit all 15!
    L._write_real_aliases(pfx, ["janedoee", "jdoeex"])
    got = 0
    for _ in range(6):
        n = L._stream_new_media(hub, pfx, cap=200, per_domain=4)
        got += n
        if not n:
            break
    assert got == 15, f"newly-aliased domain hid images: emitted {got} != 15"
    assert hub.total == 0


def test_cache_survives_the_crawlers_resorting_and_stays_bounded(tmp_path, monkeypatch):
    """leak_crawler re-sorts its checkpoint by size every time a site finishes: unchanged sites must stay cached at
    their new position, and entries for old positions / vanished sites must not pile up."""
    L = _load_ultra()
    root = tmp_path / "ultra"
    (root / "webscans").mkdir(parents=True)
    monkeypatch.setattr(L, "HERE", str(root))
    pfx = "webscans/webscan_sort"
    L._write_real_aliases(pfx, ["janedoee"])
    crawl_p = root / f"{pfx}.crawl.json"
    calls = []
    orig = L._wall_keep_media
    monkeypatch.setattr(L, "_wall_keep_media", lambda r, t: calls.append(r["domain"]) or orig(r, t))
    hub, recs = L.Hub(), []
    for i in range(12):
        recs.insert(0, {"domain": f"site{i:02d}.example", "pages": [],   # each new site is bigger: goes first
                        "media": [f"https://site{i:02d}.example/m/janedoee-{k}.jpg" for k in range(5 + i)]})
        crawl_p.write_text(json.dumps(recs), encoding="utf-8")
        os.utime(crawl_p, ns=(0, (i + 1) * 1_000_000_000))
        L._stream_new_media(hub, pfx)
    assert len(calls) == 12, f"unchanged sites filtered again: {len(calls)} calls for 12 sites"
    assert len(hub._wall_keep_cache) == 12
    crawl_p.write_text(json.dumps(recs[:3]), encoding="utf-8")
    os.utime(crawl_p, ns=(0, 99 * 1_000_000_000))
    L._stream_new_media(hub, pfx)
    assert len(hub._wall_keep_cache) == 3
