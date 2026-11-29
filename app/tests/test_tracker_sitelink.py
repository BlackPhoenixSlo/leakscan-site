"""CRM Contact link (GET /v1/creators/{id}?site_link=1, tracker_sitelink): the watch's Leaks minted as a public quick-scan
row and served by /api/scan-result. Real public_app.Handler on loopback (test_tracker_api.Base). All data fictional."""
import json
import os
import sqlite3
import time
import urllib.parse
from datetime import timedelta
from unittest import mock

from test_tracker_api import NOW, Base, ts
import db
import media_gather
import public_app
import tracker_db
import tracker_purge
import tracker_sitelink

WID = "w_mia_00001"
SITE = "https://abolita.example/"
THUMB = "https://encrypted-tbn0.gstatic.com/images?q=tbn:mia1"


class TestSiteLink(Base):
    def setUp(self):
        super().setUp()
        os.environ["TRACKER_SITE_URL"] = SITE
        os.environ["DATA_DIR"] = self.tmp.name
        p = mock.patch.object(public_app.RESULT_LIMITER, "allow", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.put(WID)

    def leaks(self, wid=WID):
        live = {"origin": "live", "at": ts(NOW - timedelta(hours=8)), "live_at": ts(NOW - timedelta(hours=8))}
        for i, site in enumerate(("alpha-leaks.test", "alpha-leaks.test", "beta-tube.test", "gamma-forum.test")):
            self.leak(wid, f"lk_page{i}", f"https://{site}/mia-vale-{i}", site=site, title=f"Mia Vale set {i}",
                      seen=ts(NOW - timedelta(days=7 - i)), probe=live if i != 3 else None)
        self.leak(wid, "lk_mega1", "https://s.leakshaven.com/AbC123", kind="mega", site="leakshaven.com",
                  source="mega_index", title="Mia Vale pack")

    def media_leak(self, lid, url, thumb, wid=WID, blob=None):
        self.leak(wid, lid, url, kind="media", site="alpha-leaks.test", google=True, key_suffix="#google_images")
        with tracker_db.db() as c:
            c.execute("UPDATE leaks SET thumb_url = ?, thumb_blob = ?, thumb_mime = ?, thumb_query_id = 'images|handle', "
                      "thumb_seen_at = ? WHERE leak_id = ?", (thumb, blob, "image/jpeg" if blob else None, ts(NOW), lid))

    def one(self, wid=WID, link=True, key=None):
        st, _, b = self.req("GET", f"/v1/creators/{wid}" + ("?site_link=1" if link else ""), key=key or self.a)
        self.assertEqual(st, 200)
        return b

    def slug(self, b):
        u = urllib.parse.urlsplit(b["contact_url"])
        self.assertEqual(f"{u.scheme}://{u.netloc}{u.path}", SITE)
        return urllib.parse.parse_qs(u.query)["r"][0]

    def result(self, slug):
        st, _, b = self.req("GET", f"/api/scan-result/{slug}")
        self.assertEqual(st, 200)
        return b

    def scans(self):
        with db._db() as c:
            return c.execute("SELECT COUNT(*) FROM scans").fetchone()[0]

    def links(self, wid=WID):
        with tracker_db.db() as c:
            return [r[0] for r in c.execute("SELECT slug FROM site_links WHERE watch_id = ? ORDER BY minted_at", (wid,))]

    def test_absent_without_param_or_env(self):
        self.leaks()
        self.assertNotIn("contact_url", self.one(link=False))
        self.assertEqual(self.links(), [])
        os.environ["TRACKER_SITE_URL"] = ""
        self.assertNotIn("contact_url", self.one())
        self.assertEqual(self.links(), [])
        self.assertNotIn("contact_url", self.one(link=False))

    def test_minted_result_shape(self):
        self.leaks()
        self.media_leak("lk_img1", "https://alpha-leaks.test/mia-vale-0", THUMB)
        self.media_leak("lk_img2", "https://alpha-leaks.test/mia-vale-1", "https://evil.example/x.jpg")
        b = self.one()
        r = self.result(self.slug(b))
        self.assertEqual((r["level"], r["platform"], r["handle"], r["status"]), ("low", "onlyfans.com", "miavale", "complete"))
        self.assertEqual([(h["domain"], h["occurrences"], h["method"], h["live"]) for h in r["hits"]],
                         [("alpha-leaks.test", 2, "tracker", True), ("gamma-forum.test", 1, "tracker", False),
                          ("beta-tube.test", 1, "tracker", True)])
        self.assertEqual(r["hits"][0]["url"], "https://alpha-leaks.test/mia-vale-1")
        self.assertEqual((r["hit_count"], r["domain_count"], r["google_total"]), (3, 3, 4))
        self.assertEqual({x["link"] for x in r["results"]}, {f"https://{s}/mia-vale-{i}" for i, s in enumerate(
            ("alpha-leaks.test", "alpha-leaks.test", "beta-tube.test", "gamma-forum.test"))})
        self.assertEqual(set(r["results"][0]), {"title", "link", "snippet", "thumb", "domain", "kind"})
        self.assertEqual(r["images"], [THUMB])
        self.assertEqual([(m["url"], m["host"], m["via"], m["status"]) for m in r["mega"]],
                         [("https://s.leakshaven.com/AbC123", "leakshaven.com", "leakshaven.com", "live")])
        self.assertEqual(r["profile"], {"display_name": "Mia Vale", "first_name": "Mia", "username": "miavale",
                                        "platform": "onlyfans.com", "avatar": False, "generated_by": "tracker",
                                        "accounts": [{"platform": "instagram", "handle": "miavale", "url": "https://www.instagram.com/miavale/"},
                                                     {"platform": "x", "handle": "miavale", "url": "https://x.com/miavale"}]})
        self.assertEqual(r["socials"], {"instagram": "miavale", "x": "miavale"})
        self.assertEqual(r["media"], {"status": "none"})
        text = json.dumps(r)
        for secret in (WID, "tn_tenant_a", "source", "tracker_db", "images|handle", "scan_key"):
            self.assertNotIn(secret, text)
        self.assertNotIn("watch_id", db.scan_extra(r["slug"]))

    def test_previews_off_or_blob_no_images(self):
        self.leaks()
        self.media_leak("lk_img1", "https://alpha-leaks.test/mia-vale-0", None, blob=b"\xff\xd8\xff" + b"0" * 200)
        self.assertEqual(self.result(self.slug(self.one()))["images"], [])
        self.media_leak("lk_img2", "https://alpha-leaks.test/mia-vale-1", THUMB)
        self.clock += timedelta(minutes=11)
        with mock.patch.dict(os.environ, {"TRACKER_PREVIEWS": "0"}):
            self.assertEqual(self.result(self.slug(self.one()))["images"], [])

    def test_reuse_then_new_after_change_and_throttle(self):
        self.leaks()
        s1 = self.slug(self.one())
        self.assertEqual(self.slug(self.one()), s1)
        self.clock += timedelta(minutes=11)
        self.assertEqual(self.slug(self.one()), s1)
        self.leak(WID, "lk_new", "https://delta-leaks.test/mia-vale-new", site="delta-leaks.test", seen=ts(self.clock))
        s2 = self.slug(self.one())
        self.assertNotEqual(s2, s1)
        self.assertIn("delta-leaks.test", [h["domain"] for h in self.result(s2)["hits"]])
        self.leak(WID, "lk_new2", "https://eps-leaks.test/mia-vale-x", site="eps-leaks.test", seen=ts(self.clock))
        self.clock += timedelta(minutes=9)
        self.assertEqual(self.slug(self.one()), s2)
        self.clock += timedelta(minutes=2)
        s3 = self.slug(self.one())
        self.assertNotIn(s3, (s1, s2))
        self.assertEqual(self.links(), [s1, s2, s3])
        self.assertIsNotNone(db.get_scan(s1))

    def test_new_slug_after_two_days_or_row_gone(self):
        self.leaks()
        s1 = self.slug(self.one())
        self.clock += timedelta(days=2, minutes=1)
        s2 = self.slug(self.one())
        self.assertNotEqual(s1, s2)
        self.clock += timedelta(minutes=11)
        db.delete_scan(s2)
        s3 = self.slug(self.one())
        self.assertNotIn(s3, (s1, s2))
        db.delete_scan(s3)
        self.assertNotIn("contact_url", self.one())

    def test_site_row_links_live_leak(self):
        live = {"origin": "live", "at": ts(NOW - timedelta(hours=8)), "live_at": ts(NOW - timedelta(hours=8))}
        self.leak(WID, "lk_new", "https://alpha-leaks.test/unchecked", site="alpha-leaks.test", seen=ts(NOW - timedelta(days=1)))
        self.leak(WID, "lk_old", "https://alpha-leaks.test/live", site="alpha-leaks.test", title="Mia Vale thread",
                  seen=ts(NOW - timedelta(days=5)), probe=live)
        h = self.result(self.slug(self.one()))["hits"][0]
        self.assertEqual((h["url"], h["title"], h["live"]), ("https://alpha-leaks.test/live", "Mia Vale thread", True))

    def test_gone_only_no_field(self):
        gone = {"origin": "gone", "at": ts(NOW - timedelta(hours=8)), "live_at": ts(NOW - timedelta(days=9))}
        self.leak(WID, "lk_gone", "https://alpha-leaks.test/old", probe=gone)
        before = self.scans()
        self.assertNotIn("contact_url", self.one())
        self.assertEqual((self.links(), self.scans()), ([], before))

    def test_gone_leaks_left_out(self):
        self.leaks()
        gone = {"origin": "gone", "at": ts(NOW - timedelta(hours=8)), "live_at": ts(NOW - timedelta(days=9))}
        self.leak(WID, "lk_gone", "https://zeta-gone.test/old", site="zeta-gone.test", probe=gone)
        r = self.result(self.slug(self.one()))
        self.assertNotIn("zeta-gone.test", json.dumps(r))

    def test_profile_from_public_scan_never_minted(self):
        prof = {"display_name": "Mia V.", "first_name": "Mia", "username": "MiaVale", "accounts": [], "avatar": True,
                "generated_by": "deepseek", "tagline": "ceramics and travel"}
        db.insert_scan([{"domain": "x.test"}], handle="MiaVale", platform="onlyfans.com", extra={"profile": prof})
        self.leaks()
        s1 = self.slug(self.one())
        self.assertEqual(self.result(s1)["profile"], {**prof, "avatar": False})
        self.assertIsNone(db.recent_scan("miavale", public_app.SCAN_REUSE_FIELD, "anything", 3600))
        with db._db() as c:
            keys = [k for (k,) in c.execute("SELECT json_extract(extra_json, '$.scan_key') FROM scans WHERE slug = ?", (s1,))]
        self.assertEqual(keys, [None])
        self.assertEqual(db.scan_extra(s1)["source"], "tracker")

    def test_real_scan_reuse_skips_minted_row(self):
        self.leaks()
        s1 = self.slug(self.one())
        key = public_app.scan_reuse_key("onlyfans.com", "miavale", ["miavale"], {})
        with mock.patch.object(public_app, "SCAN_REUSE_TTL", 3600):
            self.assertIsNone(db.recent_scan("miavale", public_app.SCAN_REUSE_FIELD, key, 3600))
            h = mock.Mock()
            self.assertFalse(public_app.scan_reuse_serve(h, key, "miavale", "onlyfans.com", "127.0.0.1", ["miavale"], {}))
        self.assertIsNotNone(db.get_scan(s1))

    def test_media_cache_copied(self):
        src = "cachedslug01"
        d = media_gather.media_dir(src)
        os.makedirs(d)
        with open(os.path.join(d, "0.jpg"), "wb") as fh:
            fh.write(b"\xff\xd8\xff fictional")
        media_gather._cache_save(media_gather.cache_key("onlyfans.com", "miavale"), src,
                                 [{"n": 0, "w": 400, "h": 500, "source": "instagram", "sha1": "x"}])
        self.leaks()
        slug = self.slug(self.one())
        self.assertEqual(self.result(slug)["media"], {"status": "ready"})
        st, _, m = self.req("GET", f"/api/media/{slug}")
        self.assertEqual((m["status"], len(m["images"])), ("ready", 1))
        self.assertTrue(os.path.isfile(os.path.join(media_gather.media_dir(slug), "0.jpg")))

    def test_no_media_cache_answers_none_no_gather(self):
        self.leaks()
        with mock.patch.object(media_gather, "start", side_effect=AssertionError("no gather")), \
                mock.patch.object(media_gather, "gather", side_effect=AssertionError("no gather")):
            slug = self.slug(self.one())
        st, _, m = self.req("GET", f"/api/media/{slug}")
        self.assertEqual((st, m["status"], m["images"]), (200, "none", []))

    def test_delete_drops_rows_and_media(self):
        self.leaks()
        s1 = self.slug(self.one())
        self.clock += timedelta(minutes=11)
        self.leak(WID, "lk_new", "https://delta-leaks.test/mia-vale-new", site="delta-leaks.test", seen=ts(self.clock))
        s2 = self.slug(self.one())
        os.makedirs(media_gather.media_dir(s2))
        self.assertEqual(self.req("DELETE", f"/v1/watches/{WID}", key=self.a)[0], 204)
        self.assertEqual(self.links(), [])
        self.assertEqual((db.get_scan(s1), db.get_scan(s2)), (None, None))
        self.assertFalse(os.path.isdir(media_gather.media_dir(s2)))

    def test_purge_drops_rows(self):
        self.leaks()
        s1 = self.slug(self.one())
        with tracker_db.db() as c:
            c.execute("UPDATE watches SET deleted_at = ?, purge_after = ? WHERE watch_id = ?", (ts(NOW), ts(NOW), WID))
        out = tracker_purge.run(NOW + timedelta(minutes=1))
        self.assertEqual(out["deleted_ids"], [WID])
        self.assertEqual(self.links(), [])
        self.assertIsNone(db.get_scan(s1))

    def test_other_tenant_404(self):
        self.leaks()
        st, _, b = self.req("GET", f"/v1/creators/{WID}?site_link=1", key=self.b)
        self.assertEqual(st, 404)
        self.assertEqual(self.links(), [])

    def test_public_db_locked_omits_field(self):
        self.leaks()
        lock = sqlite3.connect(db.DB_PATH, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        try:
            t0 = time.monotonic()
            b = self.one()
            took = time.monotonic() - t0
        finally:
            lock.execute("ROLLBACK")
            lock.close()
        self.assertNotIn("contact_url", b)
        self.assertLess(took, 5)
        self.assertEqual(self.links(), [])
        self.assertIn("counts", b)

    def test_url_keeps_path_and_query(self):
        self.assertEqual(tracker_sitelink.url_for("https://abolita.example/en/?ref=crm&r=old#top", "AbCdEf12"),
                         "https://abolita.example/en/?ref=crm&r=AbCdEf12#top")
        self.assertEqual(tracker_sitelink.url_for("http://127.0.0.1:18084", "AbCdEf12"), "http://127.0.0.1:18084/?r=AbCdEf12")
