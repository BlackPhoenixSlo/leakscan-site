"""Regression tests (NJC BUG B08+B11): /api/links matches metadata.jsonl on finished webscans and skips non-dict JSON lines."""
import json
import pathlib
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_L():
    saved = list(sys.path)
    sys.path.insert(0, str(ULTRA))
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("njc_b08_ls", ULTRA / "live_stream_site.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = saved


def test_b08_finished_webscan_links_match_metadata_export_and_bucket(tmp_path, monkeypatch):
    """Fails on main: _scan_links intercepts is_scan and cp before metadata.jsonl, ignoring export & bucket."""
    L = _load_L()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    L._REP_CACHE.clear()
    (tmp_path / "webscans").mkdir(parents=True)
    # Crawl has raw/echo URLs that triage/export dropped or reclassified
    (tmp_path / "webscans" / "webscan_abc.crawl.json").write_text(
        json.dumps([{
            "domain": "echo.example",
            "media": ["https://echo.example/janedoee/dropped.jpg"],
            "pages": ["https://echo.example/janedoee/"],
        }]),
        encoding="utf-8",
    )
    exdir = tmp_path / "exports" / "webscans" / "webscan_abc_latest"
    exdir.mkdir(parents=True)
    rows = [
        {"domain": "site01.example", "url": "https://site01.example/janedoee/likely1.jpg", "bucket": "LIKELY"},
        {"domain": "site02.example", "url": "https://site02.example/janedoee/maybe1.jpg", "bucket": "POSSIBLE"},
    ]
    (exdir / "metadata.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    rep = L.build_report_live(str(tmp_path), "webscans/webscan_abc")
    assert rep["total"] == 2 and rep["likely"] == 1 and rep["possible"] == 1

    all_links = L._scan_links("webscans/webscan_abc")
    likely_links = L._scan_links("webscans/webscan_abc", "LIKELY")
    possible_links = L._scan_links("webscans/webscan_abc", "POSSIBLE")

    assert all_links == [
        "https://site01.example/janedoee/likely1.jpg",
        "https://site02.example/janedoee/maybe1.jpg",
    ], f"expected export links matching report, got {all_links}"
    assert likely_links == ["https://site01.example/janedoee/likely1.jpg"]
    assert possible_links == ["https://site02.example/janedoee/maybe1.jpg"]


def test_b11_non_dict_jsonl_lines_do_not_crash_build_report_or_scan_links(tmp_path, monkeypatch):
    """Fails on main: [1, 2, 3] or \"str\" line in metadata.jsonl raises AttributeError in build_report & _scan_links."""
    L = _load_L()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    L._REP_CACHE.clear()
    exdir = tmp_path / "exports" / "webscans" / "webscan_bad_latest"
    exdir.mkdir(parents=True)
    (exdir / "metadata.jsonl").write_text(
        '[1, 2, 3]\n"just-a-string"\nnull\n42\n'
        '{"domain": "site01.example", "url": "https://site01.example/janedoee/ok.jpg", "bucket": "LIKELY"}\n',
        encoding="utf-8",
    )

    rep = L.build_report(str(tmp_path), "webscans/webscan_bad")
    assert rep["likely"] == 1 and rep["total"] == 1
    links = L._scan_links("webscans/webscan_bad")
    assert links == ["https://site01.example/janedoee/ok.jpg"]


def test_b11_broken_rows_are_skipped_and_links_still_match_report(tmp_path, monkeypatch):
    """A non-text url/domain or a line cut inside a multi-byte character must not lose the good rows."""
    L = _load_L()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    exdir = tmp_path / "exports" / "webscans" / "webscan_cut_latest"
    exdir.mkdir(parents=True)
    ok = "https://site01.example/janedoee/ok.jpg"
    (exdir / "metadata.jsonl").write_bytes(
        b'{"domain": "x.example", "url": 42}\n{"domain": "x.example", "url": ["a"]}\n'
        b'{"domain": ["x"], "url": "https://x.example/a"}\n\xff\xfe\n'
        + json.dumps({"domain": "site01.example", "url": ok, "bucket": "LIKELY"}).encode()
        + b'\n{"domain": "x.example", "url": "https://x.example/caf\xc3')

    assert L.build_report(str(tmp_path), "webscans/webscan_cut")["total"] == 1
    assert L._scan_links("webscans/webscan_cut") == [ok]


def test_scan_links_parses_an_unchanged_export_once(tmp_path, monkeypatch):
    L = _load_L()
    monkeypatch.setattr(L, "HERE", str(tmp_path))
    exdir = tmp_path / "exports" / "webscans" / "webscan_once_latest"
    exdir.mkdir(parents=True)
    meta = exdir / "metadata.jsonl"
    row = {"domain": "site01.example", "url": "https://site01.example/janedoee/1.jpg", "bucket": "LIKELY"}
    meta.write_text(json.dumps(row) + "\n", encoding="utf-8")
    parses, real = [], L._meta_rows
    monkeypatch.setattr(L, "_meta_rows", lambda m: parses.append(m) or real(m))
    for bucket in ("", "LIKELY", "POSSIBLE", ""):
        L._scan_links("webscans/webscan_once", bucket)
    assert len(parses) == 1
    row2 = dict(row, url="https://site01.example/janedoee/22.jpg")
    meta.write_text(json.dumps(row) + "\n" + json.dumps(row2) + "\n", encoding="utf-8")
    assert L._scan_links("webscans/webscan_once") == [row["url"], row2["url"]]
