"""Guards (NOC): local scan bench stub is loopback-only, deterministic, and synthetic."""
import importlib.util
import os
import pathlib
import socket
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def _load_bench():
    spec = importlib.util.spec_from_file_location("_ultra_bench_scan", ROOT / "tools" / "bench_ultra_scan.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_stub_host_model_covers_all_roles():
    bench = _load_bench()
    model = bench.build_host_model(ROOT / "ultra" / "bruqi_detection_map.json")
    assert len(model["verified"]) >= 350
    assert model["seq_hits"]
    assert model["profile_hits"]
    assert model["cf_503"]
    assert model["cf_403"]
    assert model["echo"]
    assert model["hanging"]
    assert model["reset"]
    assert model["redirect_404"]
    assert model["slow_404"]
    assert bench.HANDLE == "janedoee"


def test_sitecustomize_blocks_non_loopback_sockets(tmp_path):
    bench = _load_bench()
    (tmp_path / "sitecustomize.py").write_text(bench.SITECUSTOMIZE_SRC, encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(tmp_path),
        "ULTRA_STUB_PORT": "1",
    }
    code = (
        "import socket\n"
        "s = socket.socket()\n"
        "try:\n"
        "  s.connect(('93.184.216.34', 80))\n"
        "  raise SystemExit(2)\n"
        "except OSError as e:\n"
        "  assert 'blocked non-loopback' in str(e)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, f"guard failed: {r.stdout} {r.stderr}"
