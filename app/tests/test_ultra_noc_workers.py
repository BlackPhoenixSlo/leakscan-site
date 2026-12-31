"""Guards (NOC): scale crawler cross-host workers without weakening per-host politeness, and schedule heavy seq/adapter domains first."""
import importlib.util
import pathlib
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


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


def test_pipeline_crawler_workers_scaled_without_weakening_politeness():
    mods = _load_ultra(("pipeline_steps",))
    ps = mods["pipeline_steps"]
    step = next(s for s in ps.STEPS if s["id"] == "crawl")
    ctx = {
        "name": "janedoee", "brand": "janedoee", "slug": "janedoee", "prefix": "webscans/webscan_x",
        "aliases_file": "aliases.txt", "strong": "janedoee", "domains": "fapello.com",
        "fast": False, "web": False, "partial_crawl": False, "resume_crawl": True, "_scan_hits": True,
    }
    argv = step["cmd"](ctx)
    w = int(argv[argv.index("--workers") + 1])
    pol = float(argv[argv.index("--politeness") + 1])
    assert w >= 24, f"expected crawler cross-host workers >= 24, got {w}"
    assert pol >= 0.4, f"per-host politeness must never drop below 0.4s, got {pol}"


def test_heavy_seq_and_adapter_domains_scheduled_first_within_tier():
    mods = _load_ultra(("fetch_common", "leak_crawler"))
    lc = mods["leak_crawler"]
    assert hasattr(lc, "_domain_prio"), "leak_crawler missing _domain_prio scheduling helper"
    domains = {
        "8boobs.com": {"method": "profile"},
        "thefappening.plus": {"method": "search", "idx_type": "seq"},
        "leakgallery.com": {"method": "search", "idx_type": "id"},
        "aa.example": {"method": "profile"},
    }
    ordered = [d for d, _ in sorted(domains.items(), key=lambda kv: lc._domain_prio(kv[0], kv[1], {}))]
    assert ordered[:2] == ["leakgallery.com", "thefappening.plus"], f"heavy domains not scheduled first: {ordered}"
