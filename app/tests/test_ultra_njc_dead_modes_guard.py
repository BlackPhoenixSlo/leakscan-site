"""Guard tests (NJC PR C): dead pipeline steps/flags and legacy replay/watch server modes stay removed."""
import ast
import pathlib

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _top_defs(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.name)
    out = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    out.add(t.id)
    return out


def test_pr_c_dead_pipeline_modes_removed():
    src = (ULTRA / "pipeline_steps.py").read_text(encoding="utf-8")
    for dead in ("protect_report.js", 'id="protect"', '"--password"', '"--web"', "_scan_hits"):
        assert dead not in src, f"ultra/pipeline_steps.py still contains dead {dead}"
    assert "NODE" not in _top_defs(ULTRA / "pipeline_steps.py")


def test_pr_c_legacy_replay_watch_modes_removed_and_live_attrs_kept():
    path = ULTRA / "live_stream_site.py"
    src = path.read_text(encoding="utf-8")
    defs = _top_defs(path)
    for dead in ("interleave", "producer_replay", "producer_watch"):
        assert dead not in defs, f"ultra/live_stream_site.py still defines legacy {dead}"
    for dead in ("--demo-fallback", "--catch-up", "creatorj.crawl.json"):
        assert dead not in src, f"ultra/live_stream_site.py still references {dead}"
    tree = ast.parse(src, filename=path.name)
    hub_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Hub")
    hub_methods = {n.name for n in hub_cls.body if isinstance(n, ast.FunctionDef)}
    for dead in ("emit", "seed_seen", "finish"):
        assert dead not in hub_methods, f"Hub still defines unused legacy method {dead}"
    assert "self.auto" in src and "self.done" in src
