"""Guards (NFO): partial SSE streaming emits first non-aggregator hits early, never empty."""
import json
import os
import sys

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP not in sys.path:
    sys.path.insert(0, APP)

import cse_scanner
import leakshaven
import public_app
import web_common as wc


def test_partial_emitter_sends_once_and_skips_empty_and_aggregators(monkeypatch):
    events = []
    monkeypatch.setattr(wc, "sse", lambda h, ev, data: events.append((ev, json.loads(data))))
    emit = public_app._partial_emitter(object())

    # Empty items -> must NOT emit (never show "no leaks found" while scanning)
    emit(0, [])
    assert events == []

    # Aggregator-only items -> must NOT emit
    emit(0, [{"host": leakshaven.VIA, "link": f"https://{leakshaven.VIA}/p/1", "title": "pack"}])
    assert events == []

    # Real hits -> emits once, capped to 5, excluding aggregator host
    items = [
        {"host": leakshaven.VIA, "link": f"https://{leakshaven.VIA}/p/1", "title": "pack"},
        *[{"host": f"leak{i}.example", "link": f"https://leak{i}.example/mira", "title": f"t{i}"} for i in range(7)],
    ]
    emit(0, items)
    emit(1, items)  # second call must not re-emit
    assert len(events) == 1
    ev, data = events[0]
    assert ev == "partial"
    assert len(data["hits"]) == 5
    assert data["hit_count"] == 7
    assert all(r["domain"] != leakshaven.VIA for r in data["hits"])


def test_cse_search_wide_fires_on_call_after_first_call(monkeypatch):
    calls, seen = [], []

    def fake_call(query, key, cx, start=1, timeout=20, search_type=None, safe="off"):
        calls.append(query)
        i = len(calls)
        return {"searchInformation": {"totalResults": "10"},
                "items": [{"link": f"https://site{i}.example/mira", "title": f"mira {i}", "snippet": "s"}]}

    monkeypatch.setattr(cse_scanner, "_call", fake_call)
    monkeypatch.setenv("GOOGLE_API_KEY", "fake")
    monkeypatch.setenv("GOOGLE_CSE_ID", "fake")

    cse_scanner.cse_search_wide(["mira", "mira leak"], max_calls=2, on_call=lambda idx, items: seen.append((idx, len(items))))
    assert seen == [(0, 1), (1, 2)]
