"""Guard (NFO): profile IG/OG + avatar prefetch overlaps CSE and produces identical profile."""
import os
import sys

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP not in sys.path:
    sys.path.insert(0, APP)

import cse_scanner
import profile_extract
import public_app
import upstream_stub
from test_profile import FakeFetch, ig_routes


def test_prefetched_profile_matches_serial_profile():
    fetch = FakeFetch(ig_routes())
    llm = lambda msgs, timeout=15: dict(upstream_stub.VALID)
    p1, av1, src1 = profile_extract.build_profile(
        "onlyfans.com", upstream_stub.HANDLE, upstream_stub.CSE_ITEMS, fetch=fetch, llm=llm
    )
    join = profile_extract.start_prefetch("onlyfans.com", upstream_stub.HANDLE, fetch=fetch)
    p2, av2, src2 = profile_extract.build_profile_prefetched(
        "onlyfans.com", upstream_stub.HANDLE, upstream_stub.CSE_ITEMS, join, fetch=fetch, llm=llm
    )
    assert p1 == p2
    assert av1 == av2
    assert src1 == src2


def test_prefetch_starts_during_cse_not_after(monkeypatch):
    events = []

    def fake_call(query, key, cx, start=1, timeout=20, search_type=None, safe="off"):
        events.append("cse")
        return {"searchInformation": {"totalResults": "10"}, "items": upstream_stub.CSE_ITEMS[:2]}

    def fake_start(platform, handle, fetch=None, socials=None):
        events.append("prefetch")
        return lambda timeout=0: (None, None, None)

    monkeypatch.setattr(cse_scanner, "_call", fake_call)
    monkeypatch.setattr(profile_extract, "start_prefetch", fake_start)
    monkeypatch.setenv("GOOGLE_API_KEY", "fake")
    monkeypatch.setenv("GOOGLE_CSE_ID", "fake")
    monkeypatch.setattr(public_app, "PROFILE_ENABLED", True)

    on_call, get_pf = public_app._profile_prefetch_hook("onlyfans.com", "mira.example", {})
    cse_scanner.cse_search_wide(["mira.example", "mira.example leak"], max_calls=2, on_call=on_call)
    assert events[0] == "cse" and events[1] == "prefetch", f"expected prefetch right after 1st CSE call, got {events}"
    assert get_pf() is not None


def test_prefetch_does_not_start_on_empty_call_before_error(monkeypatch):
    started = []
    n = [0]

    def fake_call(query, key, cx, start=1, timeout=20, search_type=None, safe="off"):
        n[0] += 1
        if n[0] == 1:
            return {"searchInformation": {"totalResults": "0"}, "items": []}
        raise RuntimeError("boom")

    monkeypatch.setattr(cse_scanner, "_call", fake_call)
    monkeypatch.setattr(profile_extract, "start_prefetch", lambda *a, **kw: started.append(1))
    monkeypatch.setenv("GOOGLE_API_KEY", "fake")
    monkeypatch.setenv("GOOGLE_CSE_ID", "fake")
    monkeypatch.setattr(public_app, "PROFILE_ENABLED", True)

    on_call, get_pf = public_app._profile_prefetch_hook("onlyfans.com", "mira.example", {})
    cse_scanner.cse_search_wide(["mira.example", "mira.example leak"], max_calls=2, on_call=on_call)
    assert started == [], "must not start profile prefetch when CSE call 1 is empty and call 2 errors"
    assert get_pf() is None
