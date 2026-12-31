"""Guards (NOC): local scan bench stub is loopback-only, rate-checks hosts, catches diffs, cleans up on SIGTERM."""
import importlib.util
import json
import os
import pathlib
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def _load_bench():
    spec = importlib.util.spec_from_file_location("_ultra_bench_scan", ROOT / "tools" / "bench_ultra_scan.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_stub_host_model_covers_all_required_roles():
    bench = _load_bench()
    model = bench.build_host_model(ROOT / "ultra" / "bruqi_detection_map.json")
    assert len(model["verified"]) >= 350
    assert model["seq_hits"]["nudogram.com"]["posts"] >= 150
    assert model["seq_hits"]["thefappening.plus"]["budget_cap_503_delay"] >= 5.0
    assert model["seq_hits"]["fapello.com"]["sibling"] is True
    fail_kinds = {cfg.get("fail_once") for cfg in model["profile_hits"].values() if cfg.get("fail_once")}
    assert fail_kinds == {"503", "429", "reset", "timeout", "cf503", "cf429"}
    assert model["seq_hits"]["fapopedia.net"].get("search_403_minus1") is True
    assert model["profile_hits"]["picazor.com"].get("ddos404_minus1") is True
    assert model["profile_hits"]["fapachi.com"].get("title_fail_once_cf503") is True
    assert any(cfg.get("expand_alias") for cfg in model["profile_hits"].values())
    assert model["cf_503"] and model["cf_403"] and model["echo"] and model["hanging"] and model["reset"]
    assert bench.HANDLE == "janedoee"


def test_sitecustomize_blocks_connect_connect_ex_udp_dns_and_curl(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import ultra_bench_common as common

    (tmp_path / "sitecustomize.py").write_text(common.SITECUSTOMIZE_SRC, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    common.install_failing_curl(bin_dir)
    env = {
        "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        "PYTHONPATH": str(tmp_path),
        "ULTRA_STUB_PORT": "1",
    }
    code = (
        "import socket, subprocess\n"
        "for name, fn in [\n"
        "  ('connect', lambda: socket.socket().connect(('93.184.216.34', 80))),\n"
        "  ('connect_ex', lambda: socket.socket().connect_ex(('93.184.216.34', 80))),\n"
        "  ('udp', lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('93.184.216.34', 53))),\n"
        "  ('getaddrinfo', lambda: socket.getaddrinfo('example.com', 80)),\n"
        "  ('gethostbyname', lambda: socket.gethostbyname('example.com')),\n"
        "]:\n"
        "  try:\n"
        "    fn()\n"
        "    raise AssertionError(f'{name} was not blocked')\n"
        "  except OSError as e:\n"
        "    assert 'blocked non-loopback' in str(e), f'{name}: {e}'\n"
        "r = subprocess.run(['curl', 'https://example.com'], capture_output=True)\n"
        "assert r.returncode == 97, f'expected curl rc=97, got {r.returncode}'\n"
    )
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, f"guard failed: {r.stdout} {r.stderr}"


def test_stub_enforces_rate_429_and_fail_once_and_hanging_snapshot():
    bench = _load_bench()
    stub = bench.StubServer(ROOT / "ultra" / "bruqi_detection_map.json", new_conn_delay=0.0)
    stub.start()
    try:
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(_NoRedirect)

        def _req(host, path, step="leak_crawler(full)"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{stub.port}{path}",
                headers={"X-Stub-Host": host, "X-Stub-Scheme": "https", "X-Stub-Step": step, "X-Stub-Pid": "1"},
            )
            try:
                with opener.open(req, timeout=2) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.read()

        # Fail-once 503 fails attempt 1, fails again if >15s later (Pass 2 can't mask), succeeds on quick retry
        s1, _ = _req("topfapgirls.net", "/model/janedoee/?page=2")
        stub._fail_once_last_t[("topfapgirls.net", "/model/janedoee/?page=2")] -= 20.0
        s1b, _ = _req("topfapgirls.net", "/model/janedoee/?page=2")
        s2, body2 = _req("topfapgirls.net", "/model/janedoee/?page=2")
        assert s1 == 503 and s1b == 503 and s2 == 200 and b"fo503" in body2

        # Redirect follow (301 -> immediate target on loopback) does not trigger false 429
        r_301, _ = _req("masterfap.net", "/profile/janedoee")
        r_200, _ = _req("masterfap.net", "/janedoee/")
        assert r_301 == 301 and r_200 == 200

        # Leakgallery JSON API, expand alias page, Q1 sibling, /search 403 -> -1, ddos404 -> -1, title 503
        lg_s, lg_b = _req("api.leakgallery.com", "/profile/janedoxe")
        assert lg_s == 200 and b"janedoxe-janedoee-exp-1.jpg" in lg_b
        ot_s, ot_b = _req("onlytreon.com", "/janedoxe/")
        assert ot_s == 200 and b"janedoxe-janedoee-expand-1.jpg" in ot_b
        sib_s, sib_b = _req("fapello.com", "/janedoee-5/1/")
        assert sib_s == 200 and b"janedoee-5-sib-1-1.jpg" in sib_b
        fop_s, _ = _req("fapopedia.net", "/search/janedoee/")
        fop_p, fop_b = _req("fapopedia.net", "/janedoee-1/1/", step="leak_crawler(partial)")
        assert fop_s == 403 and fop_p == 200 and b"srch403" in fop_b
        pic_404, pic_b404 = _req("picazor.com", "/janedoee/")
        pic_200, pic_b200 = _req("picazor.com", "/janedoee-1/", step="leak_crawler(partial)")
        assert pic_404 == 404 and b"ddos-guard.net" in pic_b404 and pic_200 == 200 and b"ddos404" in pic_b200
        ta_1, _ = _req("fapachi.com", "/janedoee", step="live_stream_site.py")
        ta_2, ta_b2 = _req("fapachi.com", "/janedoee", step="live_stream_site.py")
        assert ta_1 == 503 and ta_2 == 200 and b"jdoeex" in ta_b2

        # Dynamic 429 when hitting ANY full-crawl host faster than 0.32s
        p1, _ = _req("nudogram.com", "/models/janedoee/15/")
        p2, _ = _req("nudogram.com", "/models/janedoee/16/")
        assert p1 == 200 and p2 == 429, f"expected 200 then 429 on rapid full-crawl hits, got {p1}, {p2}"

        # Hanging request is captured in snapshot_requests before it finishes
        import threading
        hanging_host = next(iter(stub.model["hanging"]))
        t = threading.Thread(target=lambda: _req(hanging_host, "/janedoee/"), daemon=True)
        t.start()
        time.sleep(0.15)
        snap = stub.snapshot_requests(time.monotonic())
        assert any(r["host"] == hanging_host and r.get("hanging") for r in snap), "hanging request missing from snapshot"
    finally:
        stub.stop()


def test_host_caps_catches_gap_and_concurrency_regressions_and_diff_catches_counts():
    bench = _load_bench()
    base_run = {
        "wall_s": 50.0, "first_leak_s": 3.0, "count_dropped": False, "scan_rc": 0,
        "analysis": {
            "cse_calls": 20,
            "by_host_all": {"fapeza.com": 10},
            "step_host_stats": {
                "leak_crawler(full)|fapeza.com": {"step": "leak_crawler(full)", "host": "fapeza.com", "calls": 10, "min_gap_s": 0.40, "max_conc": 1}
            },
        },
        "output": {
            "total": 100, "likely": 90, "possible": 10, "direct_media": 50, "pages": 50,
            "gallery_count": 5, "gimages_count": 10, "scan_rc": 0,
            "export_likely": ["a"], "export_possible": ["b"], "export_media": ["a"],
            "links_all": ["a"], "domains": [("fapeza.com", 10)], "aliases": ["janedoee"], "cse_sites": ["fapeza.com"],
        },
    }
    fast_gap_pr = json.loads(json.dumps(base_run))
    fast_gap_pr["analysis"]["step_host_stats"]["leak_crawler(full)|fapeza.com"]["min_gap_s"] = 0.05
    fast_gap_pr["analysis"]["step_host_stats"]["leak_crawler(full)|fapeza.com"]["max_conc"] = 2
    viols = bench.check_host_caps([base_run], [fast_gap_pr])
    assert any("gap" in v for v in viols) and any("conc" in v for v in viols), f"expected gap & conc violations: {viols}"

    bad_count_pr = json.loads(json.dumps(base_run))
    bad_count_pr["output"]["gallery_count"] = 4
    diffs = bench.diff_outputs(base_run["output"], bad_count_pr["output"])
    assert any("gallery_count" in d for d in diffs), f"expected gallery_count diff: {diffs}"


def test_sigterm_cleans_child_process_and_temp_dir(tmp_path):
    # Launch a tiny script using bench_ultra_scan's run_one_scan, send SIGTERM mid-scan,
    # and assert zero leftover child PIDs from pids.txt and temp dir removed.
    marker = tmp_path / "marker.txt"
    runner = tmp_path / "run_sigterm.py"
    runner.write_text(
        f"import pathlib, sys, tempfile\n"
        f"sys.path.insert(0, {str(ROOT / 'tools')!r})\n"
        f"import bench_ultra_scan as b\n"
        f"orig_mkdtemp = tempfile.mkdtemp\n"
        f"def tracked_mkdtemp(**kw):\n"
        f"  d = orig_mkdtemp(**kw)\n"
        f"  pathlib.Path({str(marker)!r}).write_text(d)\n"
        f"  return d\n"
        f"tempfile.mkdtemp = tracked_mkdtemp\n"
        f"b.run_one_scan(pathlib.Path({str(ROOT / 'ultra')!r}), no_cse=True, no_cf503=True)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen([sys.executable, str(runner)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tmp_dir = None
    try:
        for _ in range(100):
            if marker.exists():
                tmp_dir = pathlib.Path(marker.read_text().strip())
                if (tmp_dir / "pids.txt").exists() and (tmp_dir / "pids.txt").read_text().strip():
                    break
            time.sleep(0.1)
        assert tmp_dir is not None and (tmp_dir / "pids.txt").exists(), "bench did not spawn tracked server"
        pids_before = [int(ln.split()[0]) for ln in (tmp_dir / "pids.txt").read_text().splitlines() if ln.strip()]
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
        assert rc != 0
        assert not tmp_dir.exists(), f"temp dir leaked after SIGTERM: {tmp_dir}"
        for pid in pids_before:
            try:
                os.kill(pid, 0)
                raise AssertionError(f"child pid {pid} still alive after SIGTERM")
            except OSError:
                pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_shared_ultra_bench_common_used_by_both_benches(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import bench_ultra as nfo
    import bench_ultra_scan as noc
    import ultra_bench_common as common

    assert nfo.SITECUSTOMIZE_CODE is common.SITECUSTOMIZE_SRC
    assert noc.write_sitecustomize is common.write_sitecustomize
    assert nfo.diff_outputs is common.diff_outputs
    assert noc.diff_outputs is common.diff_outputs
    assert nfo.free_port is common.free_port
    assert noc.start_ultra_server is common.start_ultra_server

    j_skin = common.make_synthetic_jpeg(seed=1, skin_tone=True, min_bytes=3600)
    j_draw = common.make_synthetic_jpeg(w=120, h=90, seed=1, skin_tone=False)
    assert len(j_skin) >= 3600 and j_skin[:2] == b"\xff\xd8"
    assert len(j_draw) > 200 and j_draw[:2] == b"\xff\xd8"

    # Verify NFO's stub server + ULTRA_BENCH_STUB_PORT routing works via both urllib and http.client
    srv, port = nfo.start_stub_server(tmp_path / "cache")
    shim_dir = tmp_path / "shim"
    common.write_sitecustomize(shim_dir, bin_dir=tmp_path / "bin")
    try:
        env = {
            "PATH": str(tmp_path / "bin") + os.pathsep + os.environ.get("PATH", ""),
            "PYTHONPATH": str(shim_dir),
            "ULTRA_BENCH_STUB_PORT": str(port),
        }
        code = (
            "import http.client, socket, ssl, urllib.request\n"
            "ctx = ssl._create_unverified_context()\n"
            "assert socket.getaddrinfo('site01.example', 443)\n"
            "body = urllib.request.urlopen('https://site01.example/models/janedoee/', timeout=5, context=ctx).read()\n"
            "assert b'jdoeex' in body\n"
            "c = http.client.HTTPSConnection('site02.example', timeout=5, context=ctx)\n"
            "c.request('GET', '/models/janedoee/')\n"
            "r = c.getresponse()\n"
            "assert r.status == 200 and b'janedoee' in r.read()\n"
            "try:\n"
            "  socket.getaddrinfo('example.com', 80)\n"
            "  raise AssertionError('non-example DNS not blocked')\n"
            "except OSError:\n"
            "  pass\n"
        )
        res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=10)
        assert res.returncode == 0, f"NFO routing failed: {res.stdout} {res.stderr}"
        assert len(srv.requests) >= 2
    finally:
        srv.stop()
