"""Guard tests (NJC PR A): removed unused code/imports/params do not creep back into ultra/."""
import ast
import importlib.util
import pathlib
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _parse(name: str):
    src = (ULTRA / name).read_text(encoding="utf-8")
    return src, ast.parse(src, filename=name)


def _top_defs(tree: ast.Module) -> set[str]:
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
    return names


def _method_names(tree: ast.Module, cls_name: str) -> set[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            return {n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return set()


def test_pr_a_dead_symbols_absent():
    _, t_wc = _parse("web_common.py")
    wc_defs = _top_defs(t_wc)
    for dead in ("ALIAS_RE", "MAX_ALIASES", "clean_aliases", "stream_subprocess",
                 "run_subprocess", "CONTENT_TYPES", "serve_static", "send_simple", "client_ip"):
        assert dead not in wc_defs, f"ultra/web_common.py still defines unused {dead}"
    for keep in ("load_env", "sse_start", "sse", "sse_fail"):
        assert keep in wc_defs, f"ultra/web_common.py missing required {keep}"

    _, t_cp = _parse("chat_proxy.py")
    assert "scan_summary" not in _top_defs(t_cp)
    assert "EXAMPLE_URL_CAP" not in _top_defs(t_cp)

    _, t_ls = _parse("live_stream_site.py")
    assert "wait_after" not in _method_names(t_ls, "Hub")
    assert "wait_after" in _method_names(t_ls, "ScanJob")
    assert "_send_json_gz" not in _method_names(t_ls, "H")
    sig_fn = next(n for n in t_ls.body if isinstance(n, ast.FunctionDef) and n.name == "_session_disk_sig")
    assert [a.arg for a in sig_fn.args.args] == ["prefix", "scan"]

    _, t_mr = _parse("make_report.py")
    mr_defs = _top_defs(t_mr)
    for dead in ("dom_table", "load_contacts", "load_live"):
        assert dead not in mr_defs

    for fname, dead_names in (
        ("leak_crawler.py", ("CTX", "HEADERS")),
        ("dmca_finder.py", ("CTX", "HEADERS", "DOT_SUB")),
        ("leak_scanner.py", ("HEADERS",)),
        ("browser_common.py", ("_BLOCK_HINTS",)),
        ("recovery_demo.py", ("IMG_EXT", "_is_img")),
    ):
        _, tree = _parse(fname)
        defs = _top_defs(tree)
        for d in dead_names:
            assert d not in defs, f"ultra/{fname} still defines unused {d}"


def test_pr_a_make_report_renders_without_dead_loaders(tmp_path):
    saved_path = list(sys.path)
    sys.path.insert(0, str(ULTRA))
    try:
        spec = importlib.util.spec_from_file_location("njc_make_report", ULTRA / "make_report.py")
        mr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mr)
    finally:
        sys.path[:] = saved_path

    html = mr.render(
        name="Jane Doe", brand="Jane Doe", stamp="2027-01-01", aliases=["janedoee"],
        gallery=[], quote=250, monthly=200, n_likely=2, n_media=1,
        n_domains=1, n_sites_total=1,
        likely_dom={"site01.example": ["https://site01.example/janedoee/1.jpg"]},
        top=[("site01.example", ["https://site01.example/janedoee/1.jpg"])],
        top_max=1, n_scanned=375, shots=[], cse=None, ig="", tg="",
        ds_key="", ds_sys="", ds_model="deepseek-chat",
    )
    assert "375 known piracy domains scanned" in html
    assert "https://site01.example/janedoee/1.jpg" in html
