"""Guards (NFO): WAL synchronous=NORMAL and single-query /api/scan-result/<slug>."""
import os
import sqlite3
import sys
import tempfile

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP not in sys.path:
    sys.path.insert(0, APP)

import db
import public_app


def test_db_uses_synchronous_normal():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "test.db")
        db.init_db(p)
        with db._db(p) as c:
            sync = c.execute("PRAGMA synchronous").fetchone()[0]
        assert sync == 1, f"expected synchronous=NORMAL (1), got {sync}"


def test_scan_result_single_db_query(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "test.db")
        db.init_db(p)
        monkeypatch.setattr(db, "DB_PATH", p)
        slug = db.insert_scan(
            [{"domain": "a.example", "url": "https://a.example/1", "occurrences": 2}],
            handle="mira.example", level="low", platform="onlyfans.com",
            extra={"results": [{"link": "https://a.example/1", "domain": "a.example", "title": "t"}],
                   "profile": {"display_name": "Mira"}, "socials": {"instagram": "mira"},
                   "aliases": {"declared": ["mira.example"], "discovered": [], "socials": []},
                   "as_of": "2026-11-23T00:00:00Z"},
            path=p,
        )
        calls, db_entries = [], []
        orig_connect = sqlite3.connect
        orig_db = db._db

        def counting_connect(*a, **kw):
            calls.append(a)
            return orig_connect(*a, **kw)

        def counting_db(*a, **kw):
            db_entries.append(a)
            return orig_db(*a, **kw)

        monkeypatch.setattr(db.sqlite3, "connect", counting_connect)
        monkeypatch.setattr(db, "_db", counting_db)
        sent = {}

        class DummyHandler:
            headers = {}
            client_address = ("127.0.0.1", 12345)
            path = f"/api/scan-result/{slug}"

            def _json(self, obj, code=200, extra=None):
                sent["code"] = code
                sent["obj"] = obj

        public_app.Handler.api_scan_result(DummyHandler(), slug)
        assert sent["code"] == 200
        assert sent["obj"]["profile"] == {"display_name": "Mira"}
        assert sent["obj"]["socials"] == {"instagram": "mira"}
        assert sent["obj"]["as_of"] == "2026-11-23T00:00:00Z"
        assert len(calls) == 0, f"expected 0 new sqlite3.connect (pooled), got {len(calls)}"
        assert len(db_entries) == 1, f"expected 1 DB query in api_scan_result, got {len(db_entries)}"
