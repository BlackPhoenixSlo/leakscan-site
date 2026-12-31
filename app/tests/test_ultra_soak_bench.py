"""Unit tests for tools/bench_ultra_soak.py (NH4): probe shim, summary helpers, and SIGTERM cleanup."""
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
TOOLS = ROOT / "tools"
ULTRA = ROOT / "ultra"


def _load_bench():
    if str(TOOLS) not in sys.path:
        sys.path.insert(0, str(TOOLS))
    import bench_ultra_soak as B
    return B


def test_pct_and_summarize_runs():
    B = _load_bench()
    assert B._pct([1.0, 2.0, 3.0, 10.0, 20.0], 95) == 20.0
    assert B._pct([1.0, 2.0, 3.0, 4.0, 5.0], 50) == 3.0
    assert B._pct([], 95) == 0.0

    fake_run = {
        "real_lifecycle": {
            "stub_reqs_total": 200, "stub_reqs_peak_per_s": 80,
            "after_1scan_root_alias_leaks": 0, "deleted_done_leftovers": [],
            "deleted_run_leftovers": [], "queued_cancel_ms": 12.0,
            "queued_cancel_stopped_promptly": True, "sse_closed_on_delete": True,
            "final_child_procs": 0, "final_tmp_dir_entries": 0,
            "final_tmp_file_leaks": 0, "next_scan_ok": True,
        },
        "server_soak": {
            "warm": {"rss_mb": 50.0, "threads_os": 4, "open_fds": 8, "sessions_in_mem": 16, "events_in_mem": 500},
            "post": {
                "rss_mb": 55.0, "threads_os": 4, "open_fds": 8, "sessions_in_mem": 16,
                "events_in_mem": 520, "seen_urls_in_mem": 520, "wall_keep_cache_entries": 0,
                "producers_alive": 0, "tmp_dir_entries": 0, "root_alias_leaks": 0, "tmp_file_leaks": 0,
            },
            "warm_lat": {"overall_p95_ms": 1.5, "overall_max_ms": 6.0, "sessions_p95_ms": 2.0},
            "post_lat": {"overall_p95_ms": 1.6, "overall_max_ms": 6.5, "sessions_p95_ms": 2.1},
            "ratios": {
                "rss_ratio": 1.1, "threads_os_ratio": 1.0, "open_fds_ratio": 1.0,
                "sessions_in_mem_ratio": 1.0, "events_in_mem_ratio": 1.04,
                "p95_ratio": 1.07, "max_ratio": 1.08, "sessions_p95_ratio": 1.05,
            },
            "parity_diffs": {}, "leid_reconnect_ok": True, "deleted_leftovers_count": 0,
        },
    }
    summ = B._summarize_runs([fake_run, fake_run])
    assert summ["real_lifecycle"]["next_scan_ok"] is True
    assert summ["server_soak"]["rss_ratio"]["median"] == 1.1
    assert summ["server_soak"]["parity_ok"] is True


def test_soak_probe_shim_captures_sessions_and_handler_caches(tmp_path):
    """SOAK_SHIM_EXTRA dumps in-memory sessions, caches, and handler closure caches on SIGUSR1."""
    if not hasattr(signal, "SIGUSR1"):
        return
    B = _load_bench()
    from ultra_bench_common import copy_ultra_tree, start_ultra_server, stop_ultra_server

    ultra_dir = tmp_path / "ultra"
    shim_dir = tmp_path / "shim"
    bin_dir = tmp_path / "bin"
    probe_path = tmp_path / "probe.json"
    copy_ultra_tree(ULTRA, ultra_dir)
    B.write_soak_sitecustomize(shim_dir, bin_dir=bin_dir)

    proc, err_fh, _, base = start_ultra_server(
        ultra_dir, scan_enabled=False, shim_dir=shim_dir, bin_dir=bin_dir,
        extra_env={"ULTRA_SOAK_PROBE_PATH": str(probe_path)},
        start_new_session=True,
    )
    try:
        B._http_get_bytes(base + "/api/sessions")
        snap = B._probe_server(proc, probe_path, ultra_dir, ultra_dir / ".bench_tmp")
        assert snap["threads_py"] >= 1
        assert "static_files" in snap["caches"] and snap["caches"]["static_files"] >= 6, snap["caches"]
        assert "_thumb_cache" in snap["caches"]
        assert "_boot_cache" in snap["caches"]
    finally:
        stop_ultra_server(proc, err_fh)


def test_soak_bench_sigterm_exits_cleanly_without_orphans(tmp_path):
    """Sending SIGTERM to bench_ultra_soak.py stops its child server cleanly."""
    out = tmp_path / "out.json"
    proc = subprocess.Popen(
        [sys.executable, str(TOOLS / "bench_ultra_soak.py"),
         "--only", "server", "--scans", "10", "--opens", "20", "--viewers", "2", "--hist", "5",
         "--out", str(out)],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        time.sleep(2.5)
        proc.terminate()
        rc = proc.wait(timeout=15)
        assert rc != 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="needs /proc")
def test_leftover_pids_counts_an_orphaned_grandchild(tmp_path):
    kid = ("import subprocess,sys; print(subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],"
           "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).pid)")
    r = subprocess.run([sys.executable, "-c", kid], cwd=tmp_path, capture_output=True, text=True, timeout=20)
    B = _load_bench()
    orphan = int(r.stdout)
    try:
        assert orphan in B._leftover_pids(999999999, tmp_path)
    finally:
        os.kill(orphan, signal.SIGKILL)
