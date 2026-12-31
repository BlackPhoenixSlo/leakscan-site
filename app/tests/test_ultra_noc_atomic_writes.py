"""Guards (NOC BUG): live crawl/clean/cse/export writes are atomic and load_crawl never drops count to 0 mid-write."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
ULTRA = ROOT / "ultra"


def _load_ultra(names):
    saved_mods = {k: sys.modules.get(k) for k in names}
    saved_path = list(sys.path)
    loaded = {}
    try:
        sys.path.insert(0, str(ULTRA))
        for k in names:
            sys.modules.pop(k, None)
        for k in names:
            spec = importlib.util.spec_from_file_location(k, ULTRA / f"{k}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[k] = mod
            spec.loader.exec_module(mod)
            loaded[k] = mod
        return loaded
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_load_crawl_keeps_last_good_snapshot_on_truncated_file(tmp_path):
    mods = _load_ultra(("live_stream_site",))
    ls = mods["live_stream_site"]
    cp = tmp_path / "webscan_test.crawl.json"
    recs = [{"domain": "fapello.com", "media": [f"https://fapello.com/m/{i}.jpg" for i in range(50)], "pages": []}]
    cp.write_text(json.dumps(recs), encoding="utf-8")

    first = ls.load_crawl(str(cp))
    assert len(first) == 1 and len(first[0]["media"]) == 50

    # Simulate a truncated mid-write overwrite with a newer mtime
    cp.write_text('[{"domain": "fapello.com", "media": ["https://fapello', encoding="utf-8")
    os.utime(cp, (time.time() + 2, time.time() + 2))
    during_trunc = ls.load_crawl(str(cp))
    assert len(during_trunc) == 1 and len(during_trunc[0]["media"]) == 50, (
        f"load_crawl dropped to {during_trunc!r} on transient truncated JSON"
    )


def test_leak_crawler_atomic_checkpoint_never_exposes_truncated_json(tmp_path):
    mods = _load_ultra(("fetch_common", "leak_crawler", "live_stream_site"))
    lc = mods["leak_crawler"]
    ls = mods["live_stream_site"]
    assert hasattr(lc, "_write_json_atomic"), "leak_crawler must write crawl.json atomically via os.replace"

    cp = tmp_path / "webscan_race.crawl.json"

    def _make_payload(n_domains):
        return [
            {
                "domain": f"site{i}.example",
                "media": [f"https://site{i}.example/janedoee/img-{k}.jpg" for k in range(120)],
                "pages": [f"https://site{i}.example/janedoee/{k}/" for k in range(40)],
            }
            for i in range(n_domains)
        ]

    lc._write_json_atomic(str(cp), _make_payload(5), indent=2, ensure_ascii=False)

    stop = threading.Event()
    saw_drop = []
    reads = [0]

    def reader():
        max_raw = 0
        max_loaded = 0
        while not stop.is_set():
            try:
                with open(cp, encoding="utf-8") as fh:
                    d = json.load(fh)
                n = sum(len(r.get("media") or []) for r in d)
                if n == 0 or n < max_raw:
                    saw_drop.append(f"raw_drop:{max_raw}->{n}")
                max_raw = max(max_raw, n)
            except Exception as e:
                saw_drop.append(f"{type(e).__name__}: {e}")
            loaded = ls.load_crawl(str(cp))
            nl = sum(len(r.get("media") or []) for r in loaded)
            if nl == 0 or nl < max_loaded:
                saw_drop.append(f"load_crawl_drop:{max_loaded}->{nl}")
            max_loaded = max(max_loaded, nl)
            reads[0] += 1

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        for step in range(5, 35):
            lc._write_json_atomic(str(cp), _make_payload(step), indent=2, ensure_ascii=False)
    finally:
        stop.set()
        th.join(timeout=5)

    assert reads[0] > 0
    assert not saw_drop, f"concurrent reader saw empty/shorter crawl.json: {saw_drop[:5]}"
    assert not list(tmp_path.glob("*.tmp.*")), "leftover .tmp files after atomic writes"


def test_clean_crawl_and_export_dmca_write_atomically_without_tmp_leftovers(tmp_path):
    raw_cp = tmp_path / "webscan_x.crawl.json"
    clean_cp = tmp_path / "webscan_x.crawl.clean.json"
    recs = [{
        "domain": "fapello.com",
        "slugs": ["janedoee"],
        "pages": ["https://fapello.com/janedoee/1/"],
        "media": ["https://fapello.com/content/janedoee/janedoee-1.jpg"],
        "media_pairs": [["https://fapello.com/content/janedoee/janedoee-1.jpg", "https://fapello.com/janedoee/1/"]],
    }]
    raw_cp.write_text(json.dumps(recs), encoding="utf-8")

    r1 = subprocess.run(
        [sys.executable, str(ULTRA / "clean_crawl.py"), str(raw_cp), str(clean_cp), "--strong", "janedoee"],
        capture_output=True, text=True, timeout=15,
    )
    assert r1.returncode == 0, r1.stderr
    assert json.loads(clean_cp.read_text(encoding="utf-8"))
    assert not list(tmp_path.glob("*.tmp.*"))

    out_dir = tmp_path / "exports"
    r2 = subprocess.run(
        [sys.executable, str(ULTRA / "export_dmca.py"), "--crawl", str(clean_cp),
         "--name", "janedoee", "--slug", "janedoee", "--strong", "janedoee", "--out-dir", str(out_dir)],
        capture_output=True, text=True, timeout=15,
    )
    assert r2.returncode == 0, r2.stderr
    meta = out_dir / "janedoee_latest" / "metadata.jsonl"
    assert meta.exists() and meta.read_text(encoding="utf-8").strip()
    assert not list((out_dir / "janedoee_latest").glob("*.tmp.*"))
