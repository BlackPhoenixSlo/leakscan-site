"""Guard tests (NRT): /api/stream Last-Event-ID delta resume, zero-loss chunking, and shared 20-viewer broadcast."""
import json
import os
import shutil
import subprocess
import sys

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


def _run_py(tmp_path, script: str):
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    r = subprocess.run(
        [sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=30,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "0"},
    )
    assert r.returncode == 0, r.stderr or r.stdout


def test_stream_sse_resumes_via_last_event_id_without_resending_snapshot_or_assets(tmp_path):
    """Fails on base: /api/stream emits no id:, resends full snapshot+assets on reconnect, and truncates to new[-60:]."""
    _run_py(tmp_path, r"""
import json, select, socket, threading, time, zlib
import live_stream_site as L

sess = L.LiveSession("sseRes000001", handle="janedoee")
sess.auto = False
sess.ensure_producer = lambda: None
sess.scan.running = True
sess.scan.status = "phase 1/2"
sess.scan.cmd = "cmd one"
rep = L._empty_report()
rep.update(total=10, likely=10, direct_media=10, phase="scanning", handle="janedoee",
           domains=[{"domain": "site01.example", "n": 10}],
           by_domain={"site01.example": [{"url": f"https://site01.example/m/{i}.jpg", "kind": "image", "bucket": "LIKELY"} for i in range(10)]})
sess.hub.set_report(rep, [{"domain": "site01.example", "url": f"https://site01.example/m/{i}.jpg", "kind": "image", "bucket": "LIKELY"} for i in range(10)])
sess.hub.set_assets({"gallery": [{"src": "g0.jpg", "domain": "site01.example"}], "cse": [], "grids": [], "linkcards": [], "gimages": [{"src": "data:image/jpeg;base64," + ("A" * 4000), "host": "site01.example"}]})
with L.SESSIONS_LOCK:
    L.SESSIONS["sseRes000001"] = sess

other = L.LiveSession("sseRes000002", handle="janedoee")
other.auto = False
other.ensure_producer = lambda: None
with L.SESSIONS_LOCK:
    L.SESSIONS["sseRes000002"] = other

srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

def read_sse(path="/api/stream?job=sseRes000001", headers_extra="", stop_events=("assets",), min_frames=1, wait_s=3.0):
    s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
    try:
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept-Encoding: gzip\r\n" + headers_extra + "Connection: close\r\n\r\n").encode("latin1"))
        raw = b""
        hdr = None
        decomp = None
        sse_buf = ""
        frames = []
        raw_head = ""
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            rdy, _, _ = select.select([s], [], [], 0.1)
            if not rdy:
                if frames and sum(1 for f in frames if f["event"] in stop_events) >= min_frames:
                    break
                continue
            c = s.recv(65536)
            if not c:
                break
            raw += c
            if hdr is None and b"\r\n\r\n" in raw:
                hdr, body = raw.split(b"\r\n\r\n", 1)
                if b"content-encoding: gzip" in hdr.lower():
                    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                raw = body
            if hdr is not None and raw:
                chunk = decomp.decompress(raw) if decomp else raw
                raw = b""
                txt = chunk.decode("utf-8", "replace")
                if not raw_head:
                    raw_head = txt
                sse_buf += txt
                while "\n\n" in sse_buf:
                    fr, sse_buf = sse_buf.split("\n\n", 1)
                    if not fr.strip() or fr.strip().startswith(":"):
                        continue
                    ev = {"id": "", "event": "", "data": ""}
                    for ln in fr.splitlines():
                        if ln.startswith("id:"):
                            ev["id"] = ln[3:].strip()
                        elif ln.startswith("event:"):
                            ev["event"] = ln[6:].strip()
                        elif ln.startswith("data:"):
                            ev["data"] += ln[5:].strip()
                    frames.append(ev)
                if sum(1 for f in frames if f["event"] in stop_events) >= min_frames:
                    break
        return frames, raw_head
    finally:
        s.close()

# 1. Initial connect gets snapshot + assets with non-empty id:
f1, _ = read_sse(stop_events=("assets",), min_frames=1)
assert [f["event"] for f in f1] == ["snapshot", "assets"], [f["event"] for f in f1]
last_id = f1[-1]["id"]
assert last_id and last_id.count(":") == 2, f"missing id: {f1}"

# 2. Emit 250 events while disconnected + update scan status/cmd -> delta resume sends 0 snapshot/assets & ALL 250 events!
sess.hub.emit_many([("site01.example", f"https://site01.example/m/miss_{i}.jpg", "image") for i in range(250)])
sess.scan._set(status="phase 2/2", cmd="cmd two")
f2, _ = read_sse(headers_extra=f"Last-Event-ID: {last_id}\r\n", stop_events=("batch",), min_frames=2)
ev_types = [f["event"] for f in f2]
assert "snapshot" not in ev_types and "assets" not in ev_types, f"reconnect resent snapshot/assets: {ev_types}"
got_urls = [e["url"] for f in f2 if f["event"] == "batch" for e in json.loads(f["data"])["events"]]
assert got_urls == [f"https://site01.example/m/miss_{i}.jpg" for i in range(250)], f"lost events on resume: {len(got_urls)}"
st2 = json.loads(f2[-1]["data"])["state"]
assert (st2["scan"]["status"], st2["scan"]["cmd"]) == ("phase 2/2", "cmd two"), st2["scan"]

# 2b. Subsequent reconnect after emitting 5 more events delivers ONLY those 5 (0 repeats, 0 missing)
sess.hub.emit_many([("site01.example", f"https://site01.example/m/after_{i}.jpg", "image") for i in range(5)], count=False)
f2b, _ = read_sse(headers_extra=f"Last-Event-ID: {f2[-1]['id']}\r\n", stop_events=("batch",), min_frames=1)
assert [f["event"] for f in f2b] == ["batch"], f2b
got_2b = [e["url"] for e in json.loads(f2b[0]["data"])["events"]]
assert got_2b == [f"https://site01.example/m/after_{i}.jpg" for i in range(5)], got_2b

# 3. skip_snap=1 starts with : ok and commits an id: sync frame; stale/restart Last-Event-ID overrides skip_snap!
f3, head3 = read_sse(path=f"/api/stream?job=sseRes000001&skip_snap=1&after={sess.hub.seq}&after_ver={sess.hub._ver}", stop_events=("sync",), min_frames=1)
assert head3.startswith(": ok\n\n"), repr(head3[:40])
assert f3 and f3[0]["event"] == "sync" and f3[0]["id"], f3

f4, _ = read_sse(
    path=f"/api/stream?job=sseRes000001&skip_snap=1&after={sess.hub.seq}&after_ver={sess.hub._ver}",
    headers_extra="Last-Event-ID: deadbeef:10:1\r\n",
    stop_events=("assets",), min_frames=1,
)
assert [f["event"] for f in f4] == ["snapshot", "assets"], f"restart Last-Event-ID must override skip_snap: {f4}"

# 4. Foreign session id and malformed ids fall back cleanly to snapshot + assets
own_run = last_id.split(":")[0]
foreign_f, _ = read_sse(path="/api/stream?job=sseRes000002", stop_events=("assets",), min_frames=1)
foreign_id = foreign_f[0]["id"]
for bad in (foreign_id, own_run + ":\u00b2:0", own_run + ":" + "1" * 5000 + ":0", own_run + ":-1:0", own_run + ":999999:0", "bad"):
    fb, _ = read_sse(headers_extra=f"Last-Event-ID: {bad}\r\n", stop_events=("assets",), min_frames=1)
    assert [f["event"] for f in fb] == ["snapshot", "assets"], (bad[:32], [f["event"] for f in fb])

# 5. Ring overflow (>2000 events missed) falls back cleanly to snapshot + assets
before_ov = f2[-1]["id"]
sess.hub.emit_many([("site01.example", f"https://site01.example/m/ov_{i}.jpg", "image") for i in range(2100)], count=False)
fov, _ = read_sse(headers_extra=f"Last-Event-ID: {before_ov}\r\n", stop_events=("assets",), min_frames=1)
assert [f["event"] for f in fov] == ["snapshot", "assets"], f"overflow did not resend snapshot: {[f['event'] for f in fov]}"

# 6. Report restored to an older state at unchanged seq invalidates SSE batch/snapshot caches via _rep_id
rep_old = L._empty_report()
rep_old.update(total=5, likely=5, direct_media=5, phase="done", handle="janedoee",
               domains=[{"domain": "site01.example", "n": 5}],
               by_domain={"site01.example": [{"url": f"https://site01.example/m/{i}.jpg", "kind": "image", "bucket": "LIKELY"} for i in range(5)]})
sess.hub.set_report(rep_old, [])
f6, _ = read_sse(headers_extra=f"Last-Event-ID: {fov[-1]['id']}\r\n", stop_events=("batch",), min_frames=1)
assert json.loads(f6[0]["data"])["state"]["report"]["total"] == 5, f6

srv.shutdown()
""")


def test_shared_sse_broadcast_deduplicates_snapshots_across_20_viewers(tmp_path):
    """Fails on base: 20 concurrent SSE viewers each call hub.snapshot() per tick (~100+ calls for 4 ticks)."""
    _run_py(tmp_path, r"""
import json, socket, threading, time, zlib
import live_stream_site as L

sess = L.LiveSession("view20000001", handle="janedoee")
sess.auto = False
sess.ensure_producer = lambda: None
sess.scan.running = True
sess.scan.status = "crawling"
with L.SESSIONS_LOCK:
    L.SESSIONS["view20000001"] = sess

snap_calls = {"n": 0}
orig_snap = sess.hub.snapshot
def spy_snap(*a, **kw):
    snap_calls["n"] += 1
    return orig_snap(*a, **kw)
sess.hub.snapshot = spy_snap

srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

results = [None] * 20
ready = threading.Barrier(21)
stop_ev = threading.Event()

def client(idx):
    s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
    try:
        s.sendall(b"GET /api/stream?job=view20000001 HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept-Encoding: gzip\r\nConnection: keep-alive\r\n\r\n")
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += s.recv(65536)
        hdr, body = buf.split(b"\r\n\r\n", 1)
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if b"content-encoding: gzip" in hdr.lower() else None
        sse = ""
        last_tot = 0
        last_phase = ""
        signaled = False
        def feed(chunk):
            nonlocal sse, last_tot, last_phase, signaled
            if not chunk: return
            sse += (decomp.decompress(chunk) if decomp else chunk).decode("utf-8", "replace")
            while "\n\n" in sse:
                fr, sse = sse.split("\n\n", 1)
                ev = data = ""
                for ln in fr.splitlines():
                    if ln.startswith("event:"): ev = ln[6:].strip()
                    elif ln.startswith("data:"): data += ln[5:].strip()
                if ev == "assets" and not signaled:
                    signaled = True
                    ready.wait(timeout=10)
                if ev in ("snapshot", "batch") and data:
                    obj = json.loads(data)
                    st = obj.get("state", obj)
                    rep = st.get("report") or {}
                    last_tot = rep.get("total", last_tot)
                    last_phase = rep.get("phase", last_phase)
        feed(body)
        s.settimeout(0.2)
        while not stop_ev.is_set():
            try:
                c = s.recv(65536)
                if not c: break
                feed(c)
                if last_tot == 400 and last_phase == "done":
                    break
            except socket.timeout:
                continue
        results[idx] = (last_tot, last_phase)
    finally:
        s.close()

threads = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(20)]
for t in threads:
    t.start()
ready.wait(timeout=10)
snap_after_connect = snap_calls["n"]

# Push 4 ticks (100 -> 200 -> 300 -> 400 done)
for step in range(1, 5):
    tot = step * 100
    phase = "done" if step == 4 else "scanning"
    rep = L._empty_report()
    rep.update(total=tot, likely=tot, direct_media=tot, phase=phase, handle="janedoee",
               domains=[{"domain": "site01.example", "n": tot}],
               by_domain={"site01.example": [{"url": f"https://site01.example/m/{k}.jpg", "kind": "image", "bucket": "LIKELY"} for k in range(4)]})
    if step == 4:
        sess.scan._set(running=False, status="complete")
    sess.hub.set_report(rep, [{"domain": "site01.example", "url": f"https://site01.example/m/s{step}_{k}.jpg", "kind": "image", "bucket": "LIKELY"} for k in range(5)])
    time.sleep(0.25)

deadline = time.monotonic() + 5.0
while time.monotonic() < deadline and any(r != (400, "done") for r in results):
    time.sleep(0.05)
stop_ev.set()
for t in threads:
    t.join(timeout=2)
srv.shutdown()

assert all(r == (400, "done") for r in results), f"not all 20 viewers reached final: {results}"
assert snap_calls["n"] <= 15, f"expected <=15 shared hub.snapshot calls across 20 viewers (connect={snap_after_connect}), got {snap_calls['n']}"
""")


def test_stream_new_media_batches_emit_many_with_single_notify(tmp_path):
    """Fails on base: _stream_new_media calls hub.emit() + notify_all() once per URL (60x instead of 1x)."""
    _run_py(tmp_path, r"""
import json, os
import live_stream_site as L

os.makedirs("webscans", exist_ok=True)
urls = [f"https://site{i % 15:02d}.example/m/janedoee-{i}.jpg" for i in range(60)]
by_dom = {}
for i, u in enumerate(urls):
    by_dom.setdefault(f"site{i % 15:02d}.example", []).append(u)
with open("webscans/webscan_em.crawl.json", "w", encoding="utf-8") as fh:
    json.dump([{"domain": d, "media": ms, "pages": []} for d, ms in by_dom.items()], fh)

hub = L.Hub()
notifies = {"n": 0}
orig_notify = hub.cv.notify_all
def spy_notify():
    notifies["n"] += 1
    return orig_notify()
hub.cv.notify_all = spy_notify

n = L._stream_new_media(hub, "webscans/webscan_em", cap=60, per_domain=4)
assert n == 60, f"expected 60 emitted, got {n}"
assert notifies["n"] == 1, f"expected 1 batched notify_all(), got {notifies['n']}"
""")


def test_cut_between_snapshot_and_assets_and_state_once_per_catch_up(tmp_path):
    """The snapshot frame must carry no id: a viewer cut before `assets` would resume and never get the images.
    A catch-up split in chunks carries the full state only once, on the last chunk."""
    _run_py(tmp_path, r"""
import json, socket, threading
import live_stream_site as L

sess = L.LiveSession("sseCut000001", handle="janedoee")
sess.auto = False
sess.ensure_producer = lambda: None
sess.scan.running = True
sess.hub.set_report(L._empty_report(), [])
with L.SESSIONS_LOCK:
    L.SESSIONS["sseCut000001"] = sess
srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

def frames(n, extra=""):
    s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
    s.sendall(f"GET /api/stream?job=sseCut000001 HTTP/1.1\r\nHost: 127.0.0.1\r\n{extra}\r\n".encode())
    buf = b""
    while b"\r\n\r\n" not in buf or buf.split(b"\r\n\r\n", 1)[1].count(b"\n\n") < n:
        c = s.recv(65536)
        assert c, buf[-200:]
        buf += c
    s.close()
    return [dict(l.split(": ", 1) for l in f.splitlines() if ": " in l)
            for f in buf.split(b"\r\n\r\n", 1)[1].decode().split("\n\n")[:n]]

snap, assets = frames(2)
assert (snap["event"], assets["event"]) == ("snapshot", "assets")
assert "id" not in snap, snap["id"]
sess.hub.emit_many([("site01.example", f"https://site01.example/m/{i}.jpg", "image") for i in range(450)])
fs = frames(3, f"Last-Event-ID: {assets['id']}\r\n")
d = [json.loads(f["data"]) for f in fs]
assert [len(x["events"]) for x in d] == [200, 200, 50]
assert ["state" in x for x in d] == [False, False, True]
# cut after the first chunk: the rest and the state still arrive
fs = frames(2, f"Last-Event-ID: {fs[0]['id']}\r\n")
d = [json.loads(f["data"]) for f in fs]
assert [len(x["events"]) for x in d] == [200, 50] and "state" in d[-1]
""")
