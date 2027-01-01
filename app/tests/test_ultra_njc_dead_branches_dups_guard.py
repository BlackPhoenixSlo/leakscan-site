"""Guard tests (NJC PR D): dead branches/duplicates stay removed and SSE errors log instead of swallowing."""
import io
import importlib.util
import pathlib
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load(names):
    saved_mods = {k: sys.modules.get(k) for k in names}
    saved_path = list(sys.path)
    out = {}
    try:
        sys.path.insert(0, str(ULTRA))
        for k in names:
            sys.modules.pop(k, None)
        for k in names:
            spec = importlib.util.spec_from_file_location(k, ULTRA / f"{k}.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[k] = mod
            spec.loader.exec_module(mod)
            out[k] = mod
        return out
    finally:
        sys.path[:] = saved_path
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_pr_d_dead_branches_and_duplicates_removed():
    ls = (ULTRA / "live_stream_site.py").read_text(encoding="utf-8")
    assert "return h_sig, sc_sig, sc_sig[6]" not in ls
    assert 'page_html.split(b"<script>\\n", 1)' not in ls
    assert 'use_gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()' not in ls
    assert "print(f\"[sse] {type(exc).__name__}: {exc}\", file=sys.stderr)" in ls
    assert "print(f\"[scan-sse] {type(exc).__name__}: {exc}\", file=sys.stderr)" in ls

    ci = (ULTRA / "collect_images.py").read_text(encoding="utf-8")
    assert '("empty" if not raw else "empty")' not in ci

    ws = (ULTRA / "web_search.py").read_text(encoding="utf-8")
    assert "if kept == 0 and not raw:" not in ws

    rd = (ULTRA / "recovery_demo.py").read_text(encoding="utf-8")
    assert "def _load_block(" not in rd

    mr = (ULTRA / "make_report.py").read_text(encoding="utf-8")
    assert "def _load_env(" not in mr
    assert "from web_common import load_env" in mr


def test_pr_d_leak_scanner_scans_search_html_once(monkeypatch):
    mods = _load(("fetch_common", "leak_evidence", "leak_scanner"))
    sc = mods["leak_scanner"]
    le = mods["leak_evidence"]
    calls = []
    orig_cm = le.content_matches

    def counting_cm(body, variants):
        calls.append(len(body))
        return orig_cm(body, variants)

    monkeypatch.setattr(le, "content_matches", counting_cm)
    monkeypatch.setattr(
        sc, "fetch",
        lambda url, timeout: (200, '<html><a href="/video/janedoee-clip-1">janedoee</a> janedoee</html>'),
    )
    rec = sc.check(
        "site01.example",
        {"check_url": "https://site01.example/search/{name}", "method": "search"},
        "janedoee",
        timeout=5,
        min_occ=1,
    )
    assert rec["hit"] is True
    assert rec["evidence"] == "search-verified"
    assert rec["content_matches"] == 1
    assert len(calls) == 1, f"expected single content_matches scan, got {len(calls)}"


def test_pr_d_sse_logs_unexpected_error_and_stays_quiet_on_disconnect(capsys):
    mods = _load(("mega_packs", "live_stream_site"))
    L = mods["live_stream_site"]
    Handler = L.make_handler(L.PAGE.encode("utf-8"))

    def make_fake(err):
        h = Handler.__new__(Handler)
        h.path = "/api/stream"
        h.headers = {}
        h.close_connection = False
        h.send_response = lambda code: None
        h.send_header = lambda k, v: None
        h.end_headers = lambda: None
        h._resolve_session = lambda: L.LANDING

        class _BadW:
            def write(self, data):
                raise err
            def flush(self):
                pass
        h.wfile = _BadW()
        return h

    h_disc = make_fake(BrokenPipeError("client gone"))
    h_disc._sse()
    assert h_disc.close_connection is True
    assert capsys.readouterr().err == ""

    h_err = make_fake(RuntimeError("unexpected sse boom"))
    h_err._sse()
    assert h_err.close_connection is True
    err_out = capsys.readouterr().err
    assert "[sse] RuntimeError: unexpected sse boom" in err_out


def test_pr_d_web_search_still_unwraps_bing_redirects():
    import ast
    import base64
    from urllib.parse import parse_qs, urlparse

    src = (ULTRA / "web_search.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "unwrap")
    ns = {"parse_qs": parse_qs, "urlparse": urlparse}
    exec(compile(ast.Module([fn], []), "web_search.py", "exec"), ns)
    url = "https://site01.example/janedoee/?a=b~c"
    enc = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
    assert ns["unwrap"](f"https://www.bing.com/ck/a?p=1&u=a1{enc}") == url
    assert ns["unwrap"]("https://www.bing.com/ck/a?p=1") is None
