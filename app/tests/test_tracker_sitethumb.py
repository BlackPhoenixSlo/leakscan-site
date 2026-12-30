"""Leak-site images (tracker_sitethumb): candidate scoring, the downscale, the run over live page Leaks, the `site`
preview and the thumb route. Pages and images come from in-process stubs; no network. All data fictional."""
import http.client
import io
import os
from datetime import timedelta
from unittest import mock

from PIL import Image

from test_tracker_api import NOW, Base, ts
import tracker_db
import tracker_lanes
import tracker_probe
import tracker_sitethumb as st

PAGE = "https://example-leaks.test/miavale"
GALLERY = """<html><head><meta content="https://example-leaks.test/og/miavale_cover.jpg" property="og:image"></head><body>
<img src="/img/logo.png" alt="site"><img class="w-24 rounded-full" src="/content/miavale/avatar_1.jpg" alt="miavale">
<img src="/content/m/i/miavale/1000/miavale_0001.jpg" alt="miavale Nude Leaked Photo #1">
<img data-src="https://cdn.example-leaks.test/m/miavale/full/miavale_0002.jpeg" src="data:image/gif;base64,R0lGOD">
<img src="/content/other_model/1.jpg" alt="Other model"><img src="/content/miavale/tiny.jpg" width="40">
<img src="https://cdn2.example-leaks.test/wp/abc123.webp?w=800" alt="Mia Nude Leaked OnlyFans Photo"></body></html>"""


def picture(w=1200, h=800, fmt="PNG"):
    out = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 90)).save(out, fmt)
    return out.getvalue()


class TestCandidates(Base):
    def test_scores_and_order(self):
        got = st.candidates(PAGE, GALLERY, ["miavale", "mia.vale.x"])
        self.assertEqual(got, ["https://example-leaks.test/og/miavale_cover.jpg",
                               "https://example-leaks.test/content/m/i/miavale/1000/miavale_0001.jpg",
                               "https://cdn.example-leaks.test/m/miavale/full/miavale_0002.jpeg"])
        self.assertEqual(st.candidates(PAGE, GALLERY, ["nobody_here"]),
                         ["https://example-leaks.test/og/miavale_cover.jpg",
                          "https://example-leaks.test/content/m/i/miavale/1000/miavale_0001.jpg",
                          "https://cdn2.example-leaks.test/wp/abc123.webp?w=800"])
        self.assertEqual(st.candidates(PAGE, "<img src='javascript:x'><img src='/a.svg'>", ["miavale"]), [])
        self.assertEqual(st.candidates(PAGE, "<img src=", ["miavale"]), [])

    def test_malformed_src_skips_only_that_image(self):
        html = (
            '<img src="http://[::1" alt="miavale">'
            '<img src="/content/miavale/good_1.jpg" alt="miavale">'
            '<img src="http://bad]ipv6/miavale.jpg" alt="miavale">'
        )
        self.assertEqual(
            st.candidates(PAGE, html, ["miavale"]),
            ["https://example-leaks.test/content/miavale/good_1.jpg"],
        )

    def test_shrink(self):
        mime, out = st.shrink(picture())
        self.assertEqual(mime, "image/jpeg")
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.size, (400, 267))
        self.assertIsNone(st.shrink(b"<html>not an image</html>"))
        self.assertIsNone(st.shrink(picture(20, 20)))
        self.assertIsNone(st.shrink(b"\xff\xd8\xff" + b"\0" * (st.RAW_KEEP + 1)))
        self.assertEqual(st.shrink(b"\xff\xd8\xff" + b"\0" * 100), ("image/jpeg", b"\xff\xd8\xff" + b"\0" * 100))


class TestRun(Base):
    def setUp(self):
        super().setUp()
        os.environ.pop("TRACKER_PREVIEWS", None)
        self.put("w_mia_00001")
        self.put("w_ash_00002", account_id="acc-2", username="rowanash", aliases=[])
        live = {"origin": "live", "at": ts(NOW)}
        self.leak("w_mia_00001", "lk_p1", PAGE, probe=live)
        self.leak("w_ash_00002", "lk_p2", PAGE, probe=live)
        self.leak("w_mia_00001", "lk_dead", "https://example-leaks.test/gone", probe={"origin": "gone", "at": ts(NOW)})
        self.leak("w_mia_00001", "lk_new", "https://example-leaks.test/unprobed")
        self.pages, self.images = [], []
        self.page_answer = (200, GALLERY)
        self.image_answer = {}
        tracker_probe.set_fetcher(lambda u: (self.pages.append(u), self.page_answer)[1])
        self.addCleanup(tracker_probe.set_fetcher, None)
        st.set_image_fetcher(lambda u, ref: (self.images.append((u, ref)), self.image_answer.get(u, (404, b"")))[1])
        self.addCleanup(st.set_image_fetcher, None)

    def row(self, lid):
        with tracker_db.db() as c:
            return dict(c.execute("SELECT * FROM leaks WHERE leak_id = ?", (lid,)).fetchone())

    def test_first_working_candidate_kept_per_key(self):
        self.image_answer = {"https://example-leaks.test/content/m/i/miavale/1000/miavale_0001.jpg": (200, picture())}
        self.assertEqual(st.run(), {"keys": 1, "stored": 1})
        self.assertEqual(self.pages, [PAGE])
        self.assertEqual([u for u, _ in self.images], ["https://example-leaks.test/og/miavale_cover.jpg",
                                                       "https://example-leaks.test/content/m/i/miavale/1000/miavale_0001.jpg"])
        self.assertEqual({ref for _, ref in self.images}, {PAGE})
        for lid in ("lk_p1", "lk_p2"):
            r = self.row(lid)
            self.assertEqual((r["site_thumb_mime"], r["site_thumb_at"], r["site_thumb_tried_at"]), ("image/jpeg", ts(NOW), ts(NOW)))
        self.assertIsNone(self.row("lk_dead")["site_thumb_tried_at"])
        self.assertIsNone(self.row("lk_new")["site_thumb_tried_at"])
        self.assertEqual(st.run(), {"keys": 0, "stored": 0})

    def test_nothing_found_retried_after_a_week(self):
        self.assertEqual(st.run(), {"keys": 1, "stored": 0})
        self.assertIsNone(self.row("lk_p1")["site_thumb_blob"])
        self.assertEqual(self.row("lk_p1")["site_thumb_tried_at"], ts(NOW))
        self.clock = NOW + timedelta(days=6)
        self.assertEqual(st.run(), {"keys": 0, "stored": 0})
        self.clock = NOW + timedelta(days=7, seconds=1)
        self.page_answer = (403, "")
        self.assertEqual(st.run(), {"keys": 1, "stored": 0})
        self.assertEqual(len(self.pages), 2)

    def test_scoped_paused_previews_off_cap(self):
        self.assertEqual(st.run(["w_bee_none"]), {"keys": 0, "stored": 0})
        self.assertEqual(st.run([]), {"keys": 0, "stored": 0})
        with mock.patch.dict(os.environ, TRACKER_PREVIEWS="off"):
            self.assertEqual(st.run(), {"keys": 0, "stored": 0})
        self.assertEqual(st.run(cap=0), {"keys": 0, "stored": 0})
        self.assertEqual(self.pages, [])

    def test_origin_probe_lane_runs_it(self):
        with mock.patch.object(tracker_probe, "run", return_value={}), mock.patch.object(st, "run") as run:
            tracker_lanes.origin_probe(self.watch("w_mia_00001"), "2026-11-27")
        run.assert_called_once_with(["w_mia_00001"])
        with mock.patch.object(tracker_probe, "run", return_value={}), \
                mock.patch.object(st, "run", side_effect=RuntimeError("x")):
            self.assertEqual(tracker_lanes.origin_probe(self.watch("w_mia_00001"), "2026-11-27"), {})

    def test_site_preview_read_and_thumb(self):
        self.image_answer = {"https://example-leaks.test/og/miavale_cover.jpg": (200, picture())}
        st.run()
        leaks = {x["leak_id"]: x for x in self.req("GET", "/v1/creators/w_mia_00001/leaks", key=self.a)[2]["leaks"]}
        self.assertEqual(leaks["lk_p1"]["preview"], {"vertical": "site", "seen_at": ts(NOW)})
        self.assertIsNone(leaks["lk_dead"]["preview"])
        only = self.req("GET", "/v1/leaks?watch_id=w_mia_00001&preview_only=1", key=self.a)[2]["leaks"]
        self.assertEqual([x["leak_id"] for x in only], ["lk_p1"])
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.request("GET", "/v1/creators/w_mia_00001/leaks/lk_p1/thumb", headers={"Authorization": f"Bearer {self.a}"})
        r = c.getresponse()
        data = r.read()
        c.close()
        self.assertEqual((r.status, r.getheader("Content-Type")), (200, "image/jpeg"))
        self.assertEqual(data, self.row("lk_p1")["site_thumb_blob"])
        self.assertEqual(self.req("GET", "/v1/creators/w_mia_00001/leaks/lk_dead/thumb", key=self.a)[0], 404)
        self.assertEqual(self.req("GET", "/v1/creators/w_mia_00001/leaks/lk_p1/thumb", key=self.b)[0], 404)
        with mock.patch.dict(os.environ, TRACKER_PREVIEWS="off"):
            self.assertEqual(self.req("GET", "/v1/creators/w_mia_00001/leaks/lk_p1/thumb", key=self.a)[0], 404)
            leaks = {x["leak_id"]: x for x in self.req("GET", "/v1/creators/w_mia_00001/leaks", key=self.a)[2]["leaks"]}
            self.assertIsNone(leaks["lk_p1"]["preview"])
