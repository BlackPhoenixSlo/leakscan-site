"""Regression guards (NH4 BUG): root alias/tmp cleanup, queued scan cancel, grandchild reap, SSE close on delete."""
import json
import os
import pathlib
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import pytest

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_ultra():
    if str(ULTRA) not in sys.path:
        sys.path.insert(0, str(ULTRA))
    import live_stream_site as L
    import mega_packs as M
    return L, M


def test_root_alias_scratch_and_tmps_cleaned_without_touching_reports_or_campaigns(tmp_path, monkeypatch):
    """Fails on main: ultra/webscan_*-aliases.txt and *.tmp survive scan end and delete."""
    L, M = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))

    pfx = "webscans/webscan_aabbccdd11223344"
    base = "webscan_aabbccdd11223344"
    (tmp_path / "webscans").mkdir()
    (tmp_path / "exports" / "webscans" / f"{base}_latest").mkdir(parents=True)
    (tmp_path / "campaigns" / base / "triage").mkdir(parents=True)

    # Files that MUST survive _cleanup_scan_tmps (finished report + unrelated real campaign)
    report_keep = [
        tmp_path / f"{pfx}.crawl.json",
        tmp_path / f"{pfx}.real_aliases.txt",
        tmp_path / f"{pfx}.mega.json",
        tmp_path / "exports" / f"{pfx}_latest" / "metadata.jsonl",
    ]
    campaign_keep = [
        tmp_path / "realcamp-aliases.txt",
        tmp_path / "realcamp.crawl.json",
    ]
    for p in report_keep + campaign_keep:
        p.write_text("keep", encoding="utf-8")

    # Scratch files created during a scan that MUST be removed by _cleanup_scan_tmps
    scratch = [
        tmp_path / f"{base}-aliases.txt",
        tmp_path / f"{pfx}.mega.json.12345.tmp",
        tmp_path / "campaigns" / base / "triage" / "t.json.tmp.9",
    ]
    for p in scratch:
        p.write_text("scratch", encoding="utf-8")

    L._cleanup_scan_tmps(pfx)
    assert [p.name for p in scratch if p.exists()] == [], "transient scratch/root alias file leaked"
    assert all(p.exists() for p in report_keep), "_cleanup_scan_tmps deleted finished report files!"
    assert all(p.exists() for p in campaign_keep), "_cleanup_scan_tmps touched real campaign files!"

    # _wipe_webscan_scratch must remove root alias copy too, and never touch non-webscan campaigns
    (tmp_path / f"{base}-aliases.txt").write_text("scratch", encoding="utf-8")
    L._wipe_webscan_scratch(pfx)
    assert not (tmp_path / f"{base}-aliases.txt").exists(), "_wipe_webscan_scratch missed root webscan_*-aliases.txt"
    assert not (tmp_path / f"{pfx}.crawl.json").exists()
    L._wipe_webscan_scratch("realcamp")
    assert all(p.exists() for p in campaign_keep), "_wipe_webscan_scratch touched non-webscan campaign!"

    # mega_packs.save cleans its .tmp on replace error
    def fail_replace(_a, _b):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        M.save(str(tmp_path / "m.mega.json"), [])
    assert list(tmp_path.glob("*.tmp")) == [], "mega_packs.save leaked .tmp file on failure"


def test_cancel_queued_scan_exits_promptly_and_frees_slot(tmp_path, monkeypatch):
    """Fails on main: cancelling a queued scan stays blocked on _BIG_SCAN_LOCK until the running scan finishes."""
    L, _ = _load_ultra()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    (tmp_path / "webscans").mkdir()

    released = threading.Event()
    job = L.ScanJob()
    # Hold the global pipeline slot so `job` queues
    with L._BIG_SCAN_CV:
        L._BIG_SCAN_BUSY = True
    try:
        assert job.start(
            "janedoee", [], "webscans/webscan_qtest0001",
            on_release=released.set, no_cse=True, no_variations=True,
        )
        deadline = time.monotonic() + 3.0
        while job.phase != "queued" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert job.phase == "queued", f"job did not enter queued phase: {job.phase}"

        t0 = time.monotonic()
        job.cancel()
        assert released.wait(timeout=2.0), "cancelled queued scan did not release its slot promptly"
        assert time.monotonic() - t0 < 2.0
        assert not job.running
        assert job.status == "cancelled"
    finally:
        with L._BIG_SCAN_CV:
            L._BIG_SCAN_BUSY = False
            L._BIG_SCAN_CV.notify_all()


def test_cancel_reaps_grandchild_when_leader_exits_first(tmp_path):
    """Fails on main: if leader exits on SIGTERM while a grandchild ignores SIGTERM, cancel skips SIGKILL."""
    L, _ = _load_ultra()
    pid_file = tmp_path / "grandchild.pid"
    leader_code = (
        "import os, signal, subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', "
        "\"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)\"])\n"
        f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
        "print('READY', flush=True)\n"
        "signal.signal(signal.SIGTERM, lambda *a: os._exit(0))\n"
        "time.sleep(60)\n"
    )
    job = L.ScanJob()
    t = threading.Thread(target=job._run_pipeline, args=([sys.executable, "-c", leader_code],), daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists(), "grandchild did not start"
        gc_pid = int(pid_file.read_text().strip())

        job.cancel()
        t.join(timeout=5.0)
        assert not t.is_alive(), "_run_pipeline hung after cancel"

        # Grandchild must be dead (not left orphaned)
        alive = True
        for _ in range(25):
            try:
                os.kill(gc_pid, 0)
                time.sleep(0.04)
            except ProcessLookupError:
                alive = False
                break
        if alive:
            try:
                os.kill(gc_pid, 9)
            except OSError:
                pass
        assert not alive, f"grandchild pid {gc_pid} survived ScanJob.cancel()"

        # Spawning after cancel must return immediately without running a subprocess
        marker = tmp_path / "should_not_exist"
        rc = job._run_pipeline([sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"])
        assert rc == 1 and not marker.exists()
    finally:
        job.cancel()
        t.join(timeout=3.0)


def test_delete_session_closes_sse_and_stops_producer_promptly(tmp_path):
    """Fails on main: deleting a session leaves connected /api/stream SSE viewers hanging until client disconnect."""
    root = tmp_path / "ultra"
    shutil.copytree(ULTRA, root, ignore=shutil.ignore_patterns("webscans", ".live_sessions", ".env*", "exports", "campaigns"))
    script = r"""
import json, select, socket, threading, time
import live_stream_site as L

sess = L.LiveSession("delSse000001", handle="janedoee")
sess.hub.set_report(L._empty_report(["janedoee"]), [])
with L.SESSIONS_LOCK:
    L.SESSIONS["delSse000001"] = sess
sess.ensure_producer()

srv = L.ThreadingHTTPServer(("127.0.0.1", 0), L.make_handler(L.PAGE.encode()))
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()

s = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
try:
    s.sendall(b"GET /api/stream?job=delSse000001 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")
    buf = b""
    dl = time.monotonic() + 3.0
    while b"event: assets" not in buf and time.monotonic() < dl:
        rdy, _, _ = select.select([s], [], [], 0.1)
        if rdy:
            buf += s.recv(65536)
    assert b"event: assets" in buf

    t0 = time.monotonic()
    ok, err = L._delete_session("delSse000001")
    assert ok and not err

    # SSE socket must reach clean EOF promptly (< 1.5s) and producer must exit
    eof = False
    s.settimeout(0.2)
    dl = time.monotonic() + 1.5
    while time.monotonic() < dl:
        try:
            chunk = s.recv(4096)
            if not chunk:
                eof = True
                break
        except socket.timeout:
            continue
        except OSError:
            eof = True
            break
    assert eof, f"SSE stream stayed open after _delete_session ({time.monotonic() - t0:.2f}s)"
    if sess._producer is not None:
        sess._producer.join(timeout=1.5)
        assert not sess._producer.is_alive(), "producer_session stayed alive after _delete_session"
finally:
    s.close()
    srv.shutdown()
"""
    r = subprocess.run(
        [sys.executable, "-c", script], cwd=root, capture_output=True, text=True, timeout=20,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "SCAN_ENABLED": "0"},
    )
    assert r.returncode == 0, r.stderr or r.stdout
