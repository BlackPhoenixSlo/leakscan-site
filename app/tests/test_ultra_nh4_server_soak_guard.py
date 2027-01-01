"""Regression guards (NH4): bounded LRU SESSIONS, disk rebuild parity, zero idle producers, fast SSE disconnect, cached sidecars."""
import builtins
import collections
import json
import os
import pathlib
import select
import socket
import sys
import threading
import time
import urllib.request

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_ultra():
    if str(ULTRA) not in sys.path:
        sys.path.insert(0, str(ULTRA))
    import live_stream_site as L
    return L


def _seed_done_report(root: pathlib.Path, idx: int) -> tuple[str, str]:
    slug = f"doneRep{idx:05d}"
    pfx = f"webscans/webscan_{idx:08x}"
    ws = root / "webscans"
    sdir = root / ".live_sessions"
    ws.mkdir(parents=True, exist_ok=True)
    sdir.mkdir(parents=True, exist_ok=True)
    crawl = [{
        "domain": f"host{idx % 5}.example",
        "media": [
            f"https://cdn{idx % 5}.example/janedoee/{idx}_a.jpg",
            f"https://cdn{idx % 5}.example/janedoee/{idx}_b.jpg",
        ],
        "pages": [f"https://host{idx % 5}.example/janedoee/{idx}"],
    }]
    (root / f"{pfx}.crawl.json").write_text(json.dumps(crawl), encoding="utf-8")
    (root / f"{pfx}.mega.json").write_text(json.dumps([]), encoding="utf-8")
    (root / f"{pfx}.real_aliases.txt").write_text(f"janedoee{idx}\n", encoding="utf-8")
    side = {
        "slug": slug,
        "handle": f"janedoee{idx}",
        "aliases": [f"janedoee{idx}"],
        "prefix": pfx,
        "created": 1700000000.0 + idx,
    }
    (sdir / f"{slug}.json").write_text(json.dumps(side), encoding="utf-8")
    return slug, pfx


def _start_test_server(L):
    srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode("utf-8")))
    srv.daemon_threads = True
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, port, th


def _stop_test_server(srv, th):
    srv.shutdown()
    srv.server_close()
    th.join(timeout=2.0)


def _http_json(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def _read_sse_until(sock: socket.socket, marker: bytes, timeout: float = 3.0) -> bytes:
    buf = b""
    deadline = time.monotonic() + timeout
    while marker not in buf and time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        rdy, _, _ = select.select([sock], [], [], rem)
        if not rdy:
            continue
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
    return buf


def _producer_threads() -> list[threading.Thread]:
    out = []
    for th in threading.enumerate():
        if not th.is_alive():
            continue
        tgt = getattr(th, "_target", None)
        if getattr(tgt, "__name__", "") == "producer_session":
            out.append(th)
    return out


def test_sessions_lru_eviction_rebuilds_identically_and_spares_active(tmp_path, monkeypatch):
    """Fails on main: SESSIONS grows unboundedly and every opened report spawns an idle producer thread."""
    L = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    monkeypatch.setattr(L, "SESS_DIR", str(tmp_path / ".live_sessions"))
    monkeypatch.setattr(L, "SESSIONS", {})
    monkeypatch.setattr(L, "_SIDECAR_CACHE", collections.OrderedDict(), raising=False)
    monkeypatch.setattr(L, "_SESS_DIR_SIG_CACHE", [None, ()], raising=False)
    monkeypatch.setattr(L, "MAX_INMEM_SESSIONS", 6, raising=False)

    seeded = [_seed_done_report(tmp_path, i) for i in range(20)]
    slug0, pfx0 = seeded[0]

    # Open slug0 first and capture its exact report snapshot
    srv, port, th = _start_test_server(L)
    try:
        snap_before = _http_json(port, f"/api/state?job={slug0}")
        assert snap_before["report"]["total"] == 3

        # Mark slug1 running and slug2 watched — neither may ever be evicted
        s_run = L.session_get(seeded[1][0])
        s_watch = L.session_get(seeded[2][0])
        s_run.scan.running = True
        with L.SESSIONS_LOCK:
            s_watch.viewers = 1

        # Open all remaining finished reports via /s/<slug> + /api/state
        for slug, _ in seeded[3:]:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/s/{slug}", timeout=5) as r:
                assert r.status == 200
                r.read()
            st = _http_json(port, f"/api/state?job={slug}")
            assert st["report"]["total"] == 3

        # Bounded idle sessions + running/watched spared
        with L.SESSIONS_LOCK:
            idle_count = sum(1 for s in L.SESSIONS.values() if not s.scan.running and s.viewers <= 0)
            assert idle_count <= 6, f"idle SESSIONS exceeded cap: {idle_count}"
            assert seeded[1][0] in L.SESSIONS, "running scan was evicted!"
            assert seeded[2][0] in L.SESSIONS, "watched session was evicted!"
            assert slug0 not in L.SESSIONS, "oldest idle session was not evicted"

        # Zero idle producer_session threads spawned by opening unwatched finished reports
        assert len(_producer_threads()) == 0, f"unwatched finished reports spawned producers: {_producer_threads()}"

        # All on-disk report files still exist untouched
        for slug, pfx in seeded:
            assert (tmp_path / ".live_sessions" / f"{slug}.json").exists()
            assert (tmp_path / f"{pfx}.crawl.json").exists()

        # Re-opening evicted slug0 rebuilds identically from disk
        snap_after = _http_json(port, f"/api/state?job={slug0}")
        assert snap_after["report"] == snap_before["report"]
        assert snap_after["by_domain"] == snap_before["by_domain"]
        assert snap_after["asset_counts"] == snap_before["asset_counts"]

        # Writing a new .mega.json on disk is picked up inline by /api/state without a producer thread
        mega_p = tmp_path / f"{pfx0}.mega.json"
        mega_p.write_text(json.dumps([{"site": "mega.nz", "url": "https://mega.nz/folder/test123", "title": "janedoee0 pack"}]),
                          encoding="utf-8")
        # Bump mtime cleanly past any coarse filesystem tick
        st0 = mega_p.stat()
        os.utime(mega_p, ns=(st0.st_atime_ns, st0.st_mtime_ns + 2_000_000_000))
        snap_mega = _http_json(port, f"/api/state?job={slug0}")
        assert len(snap_mega["report"]["mega"]) == 1
        assert snap_mega["report"]["mega"][0]["url"] == "https://mega.nz/folder/test123"
        assert len(_producer_threads()) == 0
    finally:
        s_run.scan.running = False
        with L.SESSIONS_LOCK:
            s_watch.viewers = 0
        _stop_test_server(srv, th)


def test_sse_disconnect_fast_cleanup_and_leid_reconnect_after_eviction(tmp_path, monkeypatch):
    """Fails on main: dropped SSE viewer stays alive for 10-20s and viewers count stays 1."""
    L = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    monkeypatch.setattr(L, "SESS_DIR", str(tmp_path / ".live_sessions"))
    monkeypatch.setattr(L, "SESSIONS", {})
    monkeypatch.setattr(L, "_SIDECAR_CACHE", collections.OrderedDict(), raising=False)
    monkeypatch.setattr(L, "_SESS_DIR_SIG_CACHE", [None, ()], raising=False)
    monkeypatch.setattr(L, "MAX_INMEM_SESSIONS", 3, raising=False)

    seeded = [_seed_done_report(tmp_path, i) for i in range(8)]
    slug0 = seeded[0][0]

    srv, port, th = _start_test_server(L)
    try:
        # 1) Connect SSE viewer, read initial snapshot + assets, capture Last-Event-ID
        s1 = socket.create_connection(("127.0.0.1", port), timeout=5)
        s1.sendall(
            f"GET /api/stream?job={slug0} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode("ascii")
        )
        head1 = _read_sse_until(s1, b"event: assets", timeout=3.0)
        assert b"event: snapshot" in head1
        assert b"event: assets" in head1
        # Extract id: <run>:<seq>:<ver>
        leid = ""
        for ln in head1.decode("utf-8", "replace").splitlines():
            if ln.startswith("id: "):
                leid = ln[4:].strip()
        assert leid, f"missing SSE id in: {head1!r}"

        sess0 = L.SESSIONS[slug0]
        assert sess0.viewers == 1

        # Drop the client socket abruptly -> server must detect & decrement viewers in < 1.5s
        t0 = time.monotonic()
        s1.close()
        deadline = time.monotonic() + 2.0
        while (sess0.viewers > 0 or _producer_threads()) and time.monotonic() < deadline:
            time.sleep(0.05)
        dt = time.monotonic() - t0
        assert sess0.viewers == 0, f"SSE viewer count stayed {sess0.viewers} after disconnect"
        assert dt < 1.8, f"SSE disconnect took too long ({dt:.2f}s)"
        assert len(_producer_threads()) == 0, "producer_session did not exit after last viewer dropped"

        # 2) Evict slug0 by opening 6 other reports
        for slug, _ in seeded[1:]:
            L.session_get(slug)
        with L.SESSIONS_LOCK:
            assert slug0 not in L.SESSIONS, "slug0 should be evicted after viewer dropped"

        # 3) Reconnect with the old Last-Event-ID -> must send full snapshot + assets (not stale delta)
        s2 = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            s2.sendall(
                f"GET /api/stream?job={slug0} HTTP/1.1\r\n"
                f"Host: 127.0.0.1\r\n"
                f"Last-Event-ID: {leid}\r\n\r\n".encode("ascii")
            )
            head2 = _read_sse_until(s2, b"event: assets", timeout=3.0)
            assert b"event: snapshot" in head2, f"evicted reconnect did not send snapshot: {head2!r}"
            assert b"event: assets" in head2
            assert b'"total":3' in head2
        finally:
            s2.close()
            deadline = time.monotonic() + 2.0
            while _producer_threads() and time.monotonic() < deadline:
                time.sleep(0.05)
    finally:
        _stop_test_server(srv, th)


def test_sidecar_cache_zero_reopens_and_wall_cache_cleared(tmp_path, monkeypatch):
    """Fails on main: _sessions_list re-opens every sidecar JSON on every call and _wall_keep_cache stays populated."""
    L = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    monkeypatch.setattr(L, "SESS_DIR", str(tmp_path / ".live_sessions"))
    monkeypatch.setattr(L, "SESSIONS", {})
    monkeypatch.setattr(L, "_SIDECAR_CACHE", collections.OrderedDict(), raising=False)
    monkeypatch.setattr(L, "_SESS_DIR_SIG_CACHE", [None, ()], raising=False)

    seeded = [_seed_done_report(tmp_path, i) for i in range(15)]

    # First call populates cache
    rows1 = L._sessions_list()
    assert len(rows1) == 15

    # Second call must open 0 sidecar files
    opens = []
    real_open = builtins.open

    def counting_open(file, *a, **kw):
        if str(file).startswith(str(tmp_path / ".live_sessions")):
            opens.append(str(file))
        return real_open(file, *a, **kw)

    monkeypatch.setattr(builtins, "open", counting_open)
    rows2 = L._sessions_list()
    assert len(rows2) == 15
    assert opens == [], f"_sessions_list re-opened unchanged sidecars: {len(opens)}"

    # Removing a sidecar prunes it from _SIDECAR_CACHE
    (tmp_path / ".live_sessions" / f"{seeded[0][0]}.json").unlink()
    rows3 = L._sessions_list()
    assert len(rows3) == 14
    assert f"{seeded[0][0]}.json" not in L._SIDECAR_CACHE

    # _finalize_session clears Hub._wall_keep_cache
    sess = L.LiveSession("finTest01", handle="janedoee", prefix=seeded[1][1])
    sess.hub._wall_keep_cache["https://cdn1.example/a.jpg"] = True
    L._finalize_session(sess)
    assert sess.hub._wall_keep_cache == {}


def test_sessions_sig_stable_across_idle_eviction_reload_and_zero_scandir(tmp_path, monkeypatch):
    """Fails on unoptimized #240: evicting/reloading idle reports churns _sessions_sig and re-scans SESS_DIR."""
    L = _load_ultra()
    _tmp_app(L, tmp_path, monkeypatch, cap=3)
    monkeypatch.setattr(L, "_SIDECAR_CACHE", collections.OrderedDict())
    monkeypatch.setattr(L, "_SESS_DIR_SIG_CACHE", [None, (), {}])

    slugs = [_seed_done_report(tmp_path, i)[0] for i in range(1, 10)]
    # Open all reports once so every slug has its known total in SESSIONS or _EVICTED
    for s in slugs:
        L.session_get(s)
    sig_before = L._sessions_sig()
    rows_before = L._sessions_list()

    # Re-opening evicted slugs churns LRU between SESSIONS and _EVICTED without changing visible output
    scandirs = []
    real_scandir = os.scandir

    def counting_scandir(path="."):
        if str(path) == str(tmp_path / ".live_sessions"):
            scandirs.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    for s in slugs[:4]:
        L.session_get(s)
    assert L._sessions_sig() == sig_before, "_sessions_sig changed on idle eviction/reload"
    assert L._sessions_list() == rows_before
    assert scandirs == [], f"_sessions_list/_sessions_sig re-scanned steady SESS_DIR: {len(scandirs)}"


def _tmp_app(L, tmp_path, monkeypatch, cap=2):
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    monkeypatch.setattr(L, "SESS_DIR", str(tmp_path / ".live_sessions"))
    monkeypatch.setattr(L, "SESSIONS", {})
    monkeypatch.setattr(L, "_EVICTED", collections.OrderedDict())
    monkeypatch.setattr(L, "MAX_INMEM_SESSIONS", cap)
    monkeypatch.setattr(L, "_find_mega", lambda *a, **k: None)


def test_eviction_keeps_list_counts_order_console_and_empty_links(tmp_path, monkeypatch):
    L = _load_ultra()
    _tmp_app(L, tmp_path, monkeypatch)
    slugs = [_seed_done_report(tmp_path, i)[0] for i in range(1, 9)]
    order = [x["slug"] for x in L._sessions_list()]
    first = L.session_get(slugs[0])
    first.scan.prefix, first.scan.status, first.scan.rc, first.scan.phase = first.prefix, "complete ✓", 0, "done"
    first.scan._log("scan line")
    empty = L.LiveSession("emptyScan001", handle="janedoee")
    empty.last_used = 1.0 + time.time() - 60
    L.SESSIONS[empty.slug] = empty
    state = first.snapshot()["scan"]
    total = first.hub.total
    for s in slugs[1:]:
        L.session_get(s)
    assert slugs[0] not in L.SESSIONS and len(L.SESSIONS) == 3
    assert L.session_get(empty.slug) is empty, "a scan without results has no files: its link must stay"
    rows = [x for x in L._sessions_list() if x["slug"] != empty.slug]
    assert [x["slug"] for x in rows] == order
    assert total > 0 and all(x["total"] for x in rows)
    again = L.session_get(slugs[0])
    assert again is not first and again.snapshot()["scan"] == state and again.hub.total == total
    assert L._delete_session(slugs[1])[0] and slugs[1] not in L._EVICTED


def test_slow_reader_gets_the_whole_answer(tmp_path, monkeypatch):
    L = _load_ultra()
    _tmp_app(L, tmp_path, monkeypatch)
    slug, pfx = _seed_done_report(tmp_path, 1)
    urls = [f"https://cdn.example/janedoee/{i:06d}.jpg" for i in range(20000)]
    (tmp_path / f"{pfx}.crawl.json").write_text(json.dumps([{"domain": "host.example", "media": urls, "pages": []}]))
    srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode("utf-8")))
    srv.daemon_threads = True
    srv.RequestHandlerClass.timeout = 0.4
    srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = socket.socket()
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
        c.connect(srv.server_address)
        c.sendall(f"GET /api/links?job={slug} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        c.settimeout(5)
        got = c.recv(4096)
        time.sleep(1.2)
        size = int(got.lower().split(b"content-length: ")[1].split(b"\r")[0]) + got.index(b"\r\n\r\n") + 4
        while len(got) < size:
            part = c.recv(65536)
            assert part, f"cut off at {len(got)} of {size}"
            got += part
        t0 = time.monotonic()
        assert c.recv(1) == b"" and time.monotonic() - t0 < 3, "idle keep-alive connection must still be closed"
        c.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_session_list_sees_files_changed_in_place_and_survives_a_failed_read(tmp_path, monkeypatch):
    """Fails on a cache keyed by the directory alone: a sidecar rewritten in place never shows, one failed read empties the list."""
    L = _load_ultra()
    _tmp_app(L, tmp_path, monkeypatch, cap=3)
    monkeypatch.setattr(L, "_SIDECAR_CACHE", collections.OrderedDict())
    monkeypatch.setattr(L, "_SESS_DIR_SIG_CACHE", [None, ()])
    monkeypatch.setattr(L, "_SESS_RECHECK_S", 0, raising=False)
    slugs = [_seed_done_report(tmp_path, i)[0] for i in range(1, 6)]
    handles = lambda: {r["slug"]: r["handle"] for r in L._sessions_list()}
    assert len(handles()) == 5

    f = tmp_path / ".live_sessions" / f"{slugs[0]}.json"
    good = f.read_text(encoding="utf-8")
    f.write_text(good.replace("janedoee1", "janedoex1"), encoding="utf-8")
    assert handles()[slugs[0]] == "janedoex1"
    f.write_text("{broken", encoding="utf-8")
    assert slugs[0] not in handles()
    f.write_text(good, encoding="utf-8")
    assert handles()[slugs[0]] == "janedoee1"

    real_scandir = os.scandir

    def failing(path="."):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(os, "scandir", failing)
    assert len(handles()) == 5
    monkeypatch.setattr(os, "scandir", real_scandir)
    assert len(handles()) == 5
