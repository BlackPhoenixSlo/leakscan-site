"""Smoke tests for tools/bench_ultra_mem.py (NMP): metrics helpers, server thumb bench, SIGTERM cleanup."""
import pathlib
import signal
import subprocess
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import bench_ultra_mem as mem


def test_media_req_stats_and_agg_helpers():
    records = [
        {"route": "/media", "status": 200, "ts": 1.0, "wire_body_bytes": 4096},
        {"route": "/media", "status": 200, "ts": 1.2, "wire_body_bytes": 2048},
        {"route": "/media", "status": 404, "ts": 1.5, "wire_body_bytes": 9},
        {"route": "/media", "status": 200, "ts": 3.0, "wire_body_bytes": 2048},
        {"route": "/asset", "status": 200, "ts": 1.1, "wire_body_bytes": 8192},
    ]
    st = mem._media_req_stats(records)
    assert st["media_reqs"] == 4
    assert st["media_ok"] == 3
    assert st["media_fail"] == 1
    assert st["media_peak_per_s"] == 3
    assert st["asset_reqs"] == 1
    assert st["asset_ok"] == 1

    agg = mem._agg_num([10.0, 20.0, 30.0])
    assert agg == {"median": 20.0, "worst": 30.0, "runs": [10.0, 20.0, 30.0]}
    assert mem._diff_dict({"a": 2}, {"a": 7, "b": 3}) == {"a": 5, "b": 3}


def test_sigterm_runs_cleanup(tmp_path):
    """Stopping bench_ultra_mem via SIGTERM must run finally blocks and leave no temp dirs."""
    r = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, signal, sys, time, types
sys.path.insert(0, sys.argv[1])
pw = types.ModuleType("playwright.sync_api"); pw.sync_playwright = None
sys.modules["playwright"], sys.modules["playwright.sync_api"] = types.ModuleType("playwright"), pw
import bench_ultra_mem as bm
def stop(_cache):
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(5)
bm.start_stub_server = stop
sys.argv = ["bench_ultra_mem.py", "--mode", "thumbs"]
bm.main()
""",
            str(ROOT / "tools"),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path)},
    )
    assert r.returncode == 143, (r.returncode, r.stderr[-400:])
    assert list(tmp_path.iterdir()) == []
