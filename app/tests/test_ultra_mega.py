"""ultra/ Mega packs: which packs of the two indexes count as hers, and how they enter the report, links and page."""
import io
import json
import os
import sys
import urllib.parse

import pytest

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")


@pytest.fixture
def ultra(monkeypatch):
    """ultra/ importable for one test: it holds modules named like some of app/'s."""
    before = dict(sys.modules)
    for path in os.listdir(ULTRA):
        if path.endswith(".py"):
            sys.modules.pop(path[:-3], None)
    monkeypatch.syspath_prepend(ULTRA)
    yield
    sys.modules.clear()
    sys.modules.update(before)


@pytest.fixture
def mega(ultra):
    import mega_packs
    return mega_packs


def serve(monkeypatch, mega, answers):
    """answers: {(host, search, page): dict | Exception}; everything else answers empty."""
    def urlopen(req, timeout):
        u = urllib.parse.urlsplit(req.full_url)
        q = dict(urllib.parse.parse_qsl(u.query))
        got = answers.get((u.hostname, q["search"], int(q.get("page", 1))), {"content": [], "results": []})
        if isinstance(got, Exception):
            raise got
        return io.BytesIO(json.dumps(got).encode())
    monkeypatch.setattr(mega.urllib.request, "urlopen", urlopen)


def haven(pid, title, **kw):
    return {"id": pid, "title": title, "createdAt": "2026-12-01T10:00:00.000Z", "info": {"size": 5e9, "videos": 7}, **kw}


def share(code, title, host="https://onlyshare.info"):
    return {"display_title": title, "title": f"{title} 1.3 GB", "download_url": f"{host}/s?{code}",
            "publish_date": "2026-12-03T10:00:00-06:00", "link_size_gb": 1.3, "link_image_count": 4}


@pytest.mark.parametrize("title,hers", [
    ("JaneDoe", True), ("Jane___Doe 5.87 GB", True), ("mega pack jane doe", True),
    ("janedoex", False), ("Jane Dias", False), (None, False)])
def test_a_title_must_spell_the_name_in_whole_words(mega, title, hers):
    assert mega.names_it(title, {"janedoe"}) is hers


def test_search_reads_both_indexes_and_leaves_out_other_creators(monkeypatch, mega):
    serve(monkeypatch, mega, {
        ("api.leakshaven.com", "janedoe", 1): {"content": [
            haven("a-1", "JaneDoe"), haven("b-2", "Jane Dias"), haven("c-3", "janedoe", deleted=True),
            haven("x'><script>", "janedoe")]},
        ("onlyshare.io", "janedoe", 1): {"next": "more", "results": [share("AAA", "jane_doe", "https://lapsed.example")]},
        ("onlyshare.io", "janedoe", 2): {"results": [share("BBB", "janedoe", "onlyshare.info"),
                                                     share("CCC", "someone")]}})
    packs, failed = mega.search(["@janedoe", "Jane Doe", "jd"])
    assert failed == []
    assert [p["url"] for p in packs] == ["https://onlyshare.info/s?AAA", "https://onlyshare.info/s?BBB",
                                         "https://leakshaven.com/?id=a-1"]
    assert packs[2] == {"url": "https://leakshaven.com/?id=a-1", "title": "JaneDoe", "size": 5_000_000_000, "videos": 7,
                        "images": 0, "posted": "2026-12-01", "site": "leakshaven.com"}


def test_one_index_down_keeps_the_other(monkeypatch, mega):
    serve(monkeypatch, mega, {("onlyshare.io", "janedoe", 1): OSError("down"),
                              ("api.leakshaven.com", "janedoe", 1): {"content": [haven("a-1", "janedoe")]}})
    packs, failed = mega.search(["janedoe"])
    assert (len(packs), failed) == (1, ["onlyshare.io"])


def test_packs_enter_the_report_and_the_link_export_once(tmp_path, monkeypatch, ultra):
    import live_stream_site as site
    monkeypatch.setattr(site, "HERE", str(tmp_path))
    pack = {"url": "https://leakshaven.com/?id=a-1", "title": "janedoe", "size": 1, "videos": 1, "images": 0,
            "posted": "2026-12-01", "site": "leakshaven.com"}
    monkeypatch.setattr(site.mega_packs, "search", lambda names: ([pack], []))
    site._find_mega("webscan_x", ["janedoe"])
    rep = site._augment_report(site._empty_report(["janedoe"]), "webscan_x")
    assert (rep["total"], rep["likely"], rep["pages"], rep["n_sites"], rep["mega"]) == (1, 1, 1, 1, [pack])
    assert rep["domains"] == [{"domain": "leakshaven.com", "n": 1, "likely": 1}]
    alone = site.build_report_live(str(tmp_path), "webscan_x")
    assert (alone["phase"], alone["mega"]) == ("done", [pack])
    assert site.full_links("webscan_x") == [pack["url"]] and site.full_links("webscan_x", "POSSIBLE") == []
    site._wipe_webscan_scratch("webscan_x")
    assert site.full_links("webscan_x") == []


def test_a_failed_search_is_not_kept_as_none_found(tmp_path, monkeypatch, ultra):
    import live_stream_site as site
    monkeypatch.setattr(site, "HERE", str(tmp_path))
    monkeypatch.setattr(site.mega_packs, "search", lambda names: ([], ["onlyshare.io"]))
    site._find_mega("webscan_x", ["janedoe"])
    assert not os.path.exists(site._mega_path("webscan_x"))
