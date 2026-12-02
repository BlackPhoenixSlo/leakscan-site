"""Deep lane (tracker_deep, tracker_deep_gate, tracker_scheduler.deep_tick): the strict gate as a table (URL shapes from
the leakhunt replay), the claim / token race, purge, the scheduler's one-child spawn, caps, the leakgallery token flow
and lane_state, over a temp TRACKER_DB with a fake transport and a test detection map. No network. Fictional creators."""
import json
import os
from datetime import datetime, timezone
from unittest import mock
from urllib.parse import urlsplit

from tracker_fixture import Base, tdb, tracker_scheduler
import tracker_deep
import tracker_deep_gate as gate
import tracker_lanes
import tracker_purge

NS = ["zanewalker"]
SITE = "https://leaksite.example"
MAP = {"leaksite.example": {"method": "profile", "check_url": SITE + "/models/{name}/"},
       "tube.example": {"method": "search", "check_url": "https://tube.example/search/{name}"},
       "walled.example": {"method": "profile", "check_url": "https://walled.example/{name}/"}}


def page(title, *links, h1=""):
    return "<html><head><title>%s</title></head><body><h1>%s</h1>%s%s</body></html>" % (
        title, h1, "".join(f'<a href="{h}">x</a>' for h in links), " " * 600)


class Gate(Base):
    def test_url_gate_table(self):
        gen = {"leaksite.example/models/zane-walker"}
        for url, want in [
            ("https://picazor.com/it/zane-walker/123", None),
            ("https://fapexy.com/zane-walker-3/27/", None),
            ("https://xxxplay.example/video/88123/zane-walker-aka-zanewalker-solo", None),
            ("https://lpsg.example/threads/zane-walker.1234/", None),
            ("https://site.example/336063-zanewalker-porn-video.html", None),
            ("https://site.example/zanewalker2/", None),
            ("https://xfree.example/video?id=9&sq=zanewalker02", "query_echo"),
            ("https://24xxx.example/search/zane-walker-13/", "search_path"),
            ("https://site.example/models/zanewalkerson/", "no_identity"),
            ("https://site.example/v/timothy-champagne-zane-walker-1st-video/", "no_identity"),
            ("https://site.example/zane-walker/page/2/", "paged"),
            ("https://thefap.example/zane-walker-1515015/submit", "sub_page"),
            ("https://thefap.example/zane-walker-1515015/erofap/i1", "sub_page"),
            ("https://cams.example/tag/zanewalker", "tag_path"),
            ("https://cams.example/rss/models/zanewalker/", "tag_path"),
            ("https://tube.example/actor/zane-walker/?sort=views", "query"),
            ("https://site.example/zane-walker/?page=3", "paged"),
            ("https://cdn.example/zane-walker/1.jpg", "media"),
            ("https://leaksite.example/models/zane-walker/", "generated"),
            ("ftp://site.example/zane-walker/", "scheme"),
        ]:
            self.assertEqual(gate.url_gate(url, NS, gen), want, url)

    def test_modes(self):
        seg = "timothy-champagne-zane-walker-1st-video"
        self.assertEqual([gate.seg_match("zanewalker", seg, m) for m in gate.MODES], [False, False, False, True])
        self.assertEqual([gate.seg_match("zanewalker", "123-zane-walker-solo", m) for m in gate.MODES],
                         [False, False, True, True])
        self.assertTrue(gate.seg_match("zanewalker", "123-zane-walker-45", "lead"))

    def test_content_gate(self):
        self.assertIsNone(gate.content_gate(200, page("Zane Walker leaked"), NS))
        self.assertIsNone(gate.content_gate(200, page("Gallery", h1="zane_walker set 4"), NS))
        self.assertEqual(gate.content_gate(200, page("Another creator"), NS), "no_proof")
        self.assertEqual(gate.content_gate(404, "", NS), "dead")
        self.assertEqual(gate.content_gate(403, "", NS), "blocked")
        for title, ok in [("Zane Walker", True), ("zanewalker", True), ("zane_walker", True), ("zanewalker02 cam", True),
                          ("Zane Walkerson", False), ("ozanewalker", False), ("zanewalkers", False)]:
            self.assertEqual(gate.content_gate(200, page(title), NS) is None, ok, title)

    def test_control_url_and_echoed(self):
        tok = "qxjvwkzpmb"
        self.assertEqual(gate.control_url("https://tube.example/video/xxx/zanewalker01/", NS, tok),
                         "https://tube.example/video/xxx/qxjvwkzpmb01/")
        self.assertEqual(gate.control_url("https://t.example/videos/7/Zane_Walker-solo.html?a=1", NS, tok),
                         "https://t.example/videos/7/qxjvwkzpmb-solo.html")
        self.assertIsNone(gate.control_url("https://t.example/videos/7/", NS, tok))
        self.assertTrue(gate.echoed(200, page("Qxjvwkzpmb porn videos"), tok))
        self.assertTrue(gate.echoed(200, page("Videos", h1="qxjvwkzpmb"), tok))
        self.assertFalse(gate.echoed(200, page("Zane Walker solo"), tok))
        self.assertFalse(gate.echoed(404, page("qxjvwkzpmb"), tok))

    def test_needles_from_watch(self):
        wid = self.watch(self.tenant(), "zane_walker", aliases=["Zane Walker", "zw"])
        with tdb.db() as c:
            w = c.execute("SELECT * FROM watches WHERE watch_id = ?", (wid,)).fetchone()
        self.assertEqual(gate.needles(w), ["zanewalker"])


class Deep(Base):
    T0 = "2026-11-02T21:00:00Z"

    def setUp(self):
        super().setUp()
        mp = os.path.join(self.tmp.name, "map.json")
        with open(mp, "w", encoding="utf-8") as fh:
            json.dump(MAP, fh)
        for p in (mock.patch.object(tracker_lanes, "MAP_FILE", mp), mock.patch.object(tracker_deep, "GAP", 0),
                  mock.patch.dict(os.environ, {"TRACKER_DEEP": "1", "TRACKER_DEEP_AT": "20:00",
                                               "TRACKER_DAILY_AT": "04:00"})):
            p.start()
            self.addCleanup(p.stop)
        self.calls = []
        self.web = {}

    def fetch(self, url, headers=None):
        self.calls.append((url, headers))
        r = self.web.get(url)
        return (r[0], r[1], r[2] if len(r) > 2 else url) if r else (404, "", url)

    def site(self, n=3):
        hits = [f"{SITE}/videos/{i}-zane-walker-set/" for i in range(n)]
        self.web[SITE + "/models/zane_walker/"] = (200, page("Zane Walker", *hits, SITE + "/models/other/",
                                                             SITE + "/search/zane-walker/", "https://else.example/zane-walker/"))
        for h in hits:
            self.web[h] = (200, page("zane walker set"))
        return hits

    def leaks(self, wid):
        return self.rows("SELECT l.url, l.kind, e.data_json FROM leaks l JOIN leak_events e ON e.leak_id = l.leak_id "
                         "AND e.type = 'seen' WHERE l.watch_id = ? ORDER BY l.url", wid)

    def echo_site(self, url, headers=None):
        self.calls.append((url, headers))
        if url == SITE + "/models/zane_walker/":
            return 200, page("Zane Walker", SITE + "/video/xxx/zanewalker01/", SITE + "/video/xxx/zane-walker/"), url
        term = url.rstrip("/").rsplit("/", 1)[-1] if url.startswith(SITE + "/video/xxx/") else None
        return (200, page(f"{term} porn videos"), url) if term else (404, "", url)

    def test_echo_host_admits_nothing(self):
        wid = self.watch(self.tenant(), "zane_walker")
        wid2 = self.watch(self.tenant("B"), "zane_walker", watch_id="w_two_echo")
        out = tracker_deep.run(fetch=self.echo_site)
        self.assertEqual((out["watches"], out["admitted"], out["echo"]), (2, 0, ["leaksite.example"]))
        self.assertEqual((self.leaks(wid), self.leaks(wid2)), ([], []))
        controls = [u for u, _ in self.calls if u.startswith(SITE + "/video/xxx/") and "zane" not in u]
        self.assertEqual(len(controls), 1)
        self.assertNotIn(SITE + "/video/xxx/zanewalker01/", [u for u, _ in self.calls])

    def test_id_routed_control_not_echo(self):
        wid = self.watch(self.tenant(), "zane_walker")
        hits = self.site(2)
        real = self.fetch

        def routed(url, headers=None):
            if url.startswith(SITE + "/videos/") and "zane" not in url:
                return 200, page("zane walker set (by id)"), url
            return real(url, headers)
        self.assertEqual(tracker_deep.run(fetch=routed)["echo"], [])
        self.assertEqual([r["url"] for r in self.leaks(wid)], sorted(hits))

    def test_mirror_subdomains_admit_once(self):
        with open(tracker_lanes.MAP_FILE, "w", encoding="utf-8") as fh:
            json.dump({h: {"method": "profile", "check_url": f"https://{h}/{{name}}/"}
                       for h in ("aaa.thefap.net", "bbb.thefap.net")}, fh)
        wid = self.watch(self.tenant(), "zane_walker")
        for h in ("aaa.thefap.net", "bbb.thefap.net"):
            self.web[f"https://{h}/zane_walker/"] = (200, page("Zane Walker", f"https://{h}/zanewalker-255625/"))
            self.web[f"https://{h}/zanewalker-255625/"] = (200, page("Zanewalker leaks"))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual([r["url"] for r in self.leaks(wid)], ["https://aaa.thefap.net/zanewalker-255625/"])
        self.assertNotIn("https://bbb.thefap.net/zanewalker-255625/", [u for u, _ in self.calls])

    def test_window(self):
        at = lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
        self.assertEqual(tracker_deep.window(at("2026-11-02T21:00")), ("2026-11-02", at("2026-11-03T04:00")))
        self.assertEqual(tracker_deep.window(at("2026-11-03T03:59")), ("2026-11-02", at("2026-11-03T04:00")))
        self.assertIsNone(tracker_deep.window(at("2026-11-03T04:00")))
        self.assertIsNone(tracker_deep.window(at("2026-11-03T19:59")))

    def test_admits_gated_fetched_hrefs(self):
        wid = self.watch(self.tenant(), "zane_walker")
        hits = self.site()
        out = tracker_deep.run(fetch=self.fetch)
        self.assertEqual((out["watches"], out["admitted"]), (1, 3))
        got = self.leaks(wid)
        self.assertEqual([r["url"] for r in got], sorted(hits))
        self.assertEqual({json.loads(r["data_json"])["source"] for r in got}, {"registry_crawl"})
        self.assertFalse(self.rows("SELECT * FROM pending_hits"))
        self.assertEqual(len(self.rows("SELECT * FROM probe_state WHERE origin_status = 'live'")), 3)
        fetched = {u for u, _ in self.calls}
        self.assertNotIn(SITE + "/search/zane-walker/", fetched)
        self.assertNotIn("https://else.example/zane-walker/", fetched)
        run = self.rows("SELECT * FROM deep_runs WHERE watch_id = ?", wid)[0]
        self.assertEqual((run["status"], run["admitted"], run["night"]), ("ok", 3, "2026-11-02"))
        lane = self.rows("SELECT * FROM lane_state WHERE watch_id = ? AND lane = 'registry_crawl'", wid)[0]
        self.assertEqual((lane["state"], lane["next_attempt_on"]), ("ok", "2026-11-03"))
        self.assertFalse(self.rows("SELECT * FROM lane_day WHERE lane = 'registry_crawl'"))
        self.assertEqual(tracker_deep.run(fetch=self.fetch)["watches"], 0)

    def test_no_proof_not_admitted(self):
        wid = self.watch(self.tenant(), "zane_walker")
        hits = self.site(2)
        self.web[hits[0]] = (200, page("Someone else"))
        self.web[hits[1]] = (404, "")
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual(self.leaks(wid), [])

    def test_caps(self):
        wid = self.watch(self.tenant(), "zane_walker")
        self.site(8)
        with mock.patch.object(tracker_deep, "HOST_ADMIT_MAX", 2):
            self.assertEqual(tracker_deep.run(fetch=self.fetch)["admitted"], 2)
        wid2 = self.watch(self.tenant("B"), "zane_walker", watch_id="w_two")
        with mock.patch.object(tracker_deep, "WATCH_ADMIT_MAX", 5):
            tracker_deep.run(fetch=self.fetch)
        self.assertEqual((len(self.leaks(wid)), len(self.leaks(wid2))), (2, 5))
        self.calls.clear()
        self.watch(self.tenant("C"), "zane_walker", watch_id="w_three")
        with mock.patch.object(tracker_deep, "HOST_FETCH_MAX", 3):
            tracker_deep.run(fetch=self.fetch)
        self.assertEqual(sum(u.startswith(SITE) for u, _ in self.calls), 3)

    def use_map(self, m):
        with open(tracker_lanes.MAP_FILE, "w", encoding="utf-8") as fh:
            json.dump(m, fh)

    def test_alias_spellings_searched_and_numbered_profile_found(self):
        g = "https://gal.example"
        self.use_map({"gal.example": {"method": "search", "check_url": g + "/search/{name}",
                                      "content_url": g + "/{name}/{idx}/"}})
        wid = self.watch(self.tenant(), "zwxo_main", aliases=["zane_walker"])
        self.leak(wid, g + "/v/1/")
        self.web[g + "/search/zane-walker"] = (200, page("zane walker - Search", g + "/zane-walker-27/"))
        self.web[g + "/zane-walker-27/"] = (200, page("Zane Walker / zane_walker leaks", g + "/zane-walker-27/1/"))
        self.web[g + "/zane-walker-27/1/"] = (200, page("Zane Walker video #1"))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual([r["url"] for r in self.leaks(wid)][1:], [g + "/zane-walker-27/", g + "/zane-walker-27/1/"])
        fetched = [u for u, _ in self.calls]
        for u in ("/search/zwxo-main", "/zane-walker/", "/zane_walker/", "/zanewalker/", "/zwxo-main-1/", "/zwxo-main-2/"):
            self.assertIn(g + u, fetched)
        self.assertNotIn(g + "/zane-walker-1/", fetched)

    def test_crack_walks_numbered_profile(self):
        p = "https://prof.example/models/"
        self.use_map({"prof.example": {"method": "profile", "check_url": p + "{name}/"}})
        wid = self.watch(self.tenant(), "zane_walker")
        self.leak(wid, p + "v/1/")
        self.web[p + "zane-walker-1/"] = (200, page("Zane Walker", p + "zane-walker-1/5/", p + "zane-walker-1/"))
        self.web[p + "zane-walker-1/5/"] = (200, page("Zane Walker set 5"))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual([r["url"] for r in self.leaks(wid)], [p + "v/1/", p + "zane-walker-1/5/"])
        self.assertNotIn(p + "zane-walker-2/", [u for u, _ in self.calls])

    def test_crack_needs_title_proof(self):
        p = "https://prof.example/models/"
        self.use_map({"prof.example": {"method": "profile", "check_url": p + "{name}/"}})
        wid = self.watch(self.tenant(), "zane_walker")
        self.leak(wid, p + "v/1/")
        self.web[p + "zane-walker-1/"] = (200, page("Zane Walkerson", p + "zane-walker-1/5/"))
        self.web[p + "zane-walker-1/5/"] = (200, page("Zane Walkerson set 5"))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual([r["url"] for r in self.leaks(wid)], [p + "v/1/"])
        self.assertIn(p + "zane-walker-2/", [u for u, _ in self.calls])
        self.calls.clear()
        self.clock("2026-11-03T21:00:00Z")
        tracker_deep.run(fetch=self.fetch)
        self.assertIn(p + "zane-walker/", [u for u, _ in self.calls])
        self.assertNotIn(p + "zane-walker-2/", [u for u, _ in self.calls])

    def test_cold_host_one_spelling_in_query_no_crack(self):
        self.use_map({"q.example": {"method": "profile", "check_url": "https://q.example/u?name={name}"},
                      "p.example": {"method": "profile", "check_url": "https://p.example/{name}/"}})
        self.watch(self.tenant(), "zane_walker")
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual([u for u, _ in self.calls], ["https://p.example/zane-walker/", "https://p.example/zane_walker/",
                                                      "https://p.example/zanewalker/", "https://q.example/u?name=zane-walker"])

    def test_warm_hosts_before_rotation_leakgallery_rotates(self):
        self.use_map({"a.example": {"method": "profile", "check_url": "https://a.example/{name}/"},
                      "leakgallery.com": {"method": "search", "check_url": "https://leakgallery.com/search/{name}"},
                      "z.example": {"method": "profile", "check_url": "https://z.example/{name}/"}})
        wid = self.watch(self.tenant(), "zane")
        self.leak(wid, "https://z.example/v/1/")
        tracker_deep.run(fetch=self.fetch)
        hosts = [urlsplit(u).hostname for u, _ in self.calls if "/v/" not in u]
        self.assertEqual(hosts[:4], ["z.example", "z.example", "z.example", "a.example"])
        self.assertEqual(set(hosts[4:]), {"leakgallery.com"})

    def test_stale_memory_never_skips_or_blocks(self):
        self.use_map({"walled.example": MAP["walled.example"], "gone.example": {"method": "profile",
                                                                                 "check_url": "https://gone.example/{name}/"}})
        wid = self.watch(self.tenant(), "zane_walker")
        self.leak(wid, "https://walled.example/zane-walker-9/1/")
        self.leak(wid, "https://gone.example/zane-walker-9/1/")
        self.web["https://walled.example/zane-walker-9/"] = (403, "")
        self.web["https://gone.example/zane-walker-9/"] = (0, "")
        tracker_deep.run(fetch=self.fetch)
        fetched = [u for u, _ in self.calls]
        self.assertIn("https://walled.example/zane-walker/", fetched)
        self.assertIn("https://gone.example/zane-walker/", fetched)
        cur = json.loads(self.rows("SELECT cursor_json FROM deep_runs WHERE watch_id = ?", wid)[0]["cursor_json"])
        self.assertEqual(cur["blocked"], {})

    def test_crack_stamped_only_when_fetched(self):
        p = "https://prof.example/models/"
        self.use_map({"prof.example": {"method": "profile", "check_url": p + "{name}/"}})
        wid = self.watch(self.tenant(), "zane_walker")
        self.leak(wid, p + "v/1/")
        self.web[p + "zane-walker/"] = (200, page("Zane Walker"))
        tracker_deep.run(fetch=self.fetch)
        self.assertNotIn(p + "zane-walker-1/", [u for u, _ in self.calls])
        cur = json.loads(self.rows("SELECT cursor_json FROM deep_runs WHERE watch_id = ?", wid)[0]["cursor_json"])
        self.assertEqual(cur["cracked"], {})

    def test_warm_hosts_least_recently_walked_first(self):
        self.use_map({h: {"method": "profile", "check_url": f"https://{h}/{{name}}/"} for h in ("a.example", "b.example")})
        wid = self.watch(self.tenant(), "zane")
        self.leak(wid, "https://a.example/v/1/")
        self.leak(wid, "https://b.example/v/1/")
        with tdb.db() as c:
            c.execute("INSERT INTO deep_runs (watch_id, night, token, started_at, status, cursor_json) VALUES "
                      "(?, '2026-11-01', 't', '2026-11-01T21:00:00Z', 'ok', ?)", (wid, json.dumps({"warm": {"a.example": "2026-11-01"}})))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual([urlsplit(u).hostname for u, _ in self.calls if "/v/" not in u][:1], ["b.example"])
        cur = json.loads(self.rows("SELECT cursor_json FROM deep_runs WHERE night = '2026-11-02'")[0]["cursor_json"])
        self.assertEqual(cur["warm"], {"a.example": "2026-11-02", "b.example": "2026-11-02"})

    def test_memory_walks_known_profile(self):
        t = "https://tube.example"
        wid = self.watch(self.tenant(), "zane_walker")
        self.leak(wid, t + "/zane-walker-9/1/")
        self.web[t + "/zane-walker-9/"] = (200, page("Zane Walker", t + "/zane-walker-9/1/", t + "/zane-walker-9/2/"))
        self.web[t + "/zane-walker-9/2/"] = (200, page("Zane Walker video 2"))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual({r["url"] for r in self.leaks(wid)} - {t + "/zane-walker-9/1/"},
                         {t + "/zane-walker-9/", t + "/zane-walker-9/2/"})

    def test_unanswered_host_left_for_the_night(self):
        self.use_map({"gone.example": {"method": "profile", "check_url": "https://gone.example/{name}/"}})
        self.watch(self.tenant(), "zane_walker")
        tracker_deep.run(fetch=lambda url, headers=None: self.calls.append((url, headers)) or (0, "", url))
        self.assertEqual(len(self.calls), 1)

    def test_backend_change_clears_blocked(self):
        self.use_map({"walled.example": MAP["walled.example"]})
        wid = self.watch(self.tenant(), "zane_walker")
        self.web["https://walled.example/zane-walker/"] = (403, "")

        def via(backend):
            fn = lambda url, headers=None: self.fetch(url, headers)
            fn.backend = backend
            return fn
        tracker_deep.run(fetch=via("stdlib"))
        cur = json.loads(self.rows("SELECT cursor_json FROM deep_runs WHERE watch_id = ?", wid)[0]["cursor_json"])
        self.assertEqual((cur["blocked"], cur["backend"]), ({"walled.example": "2026-11-02"}, "stdlib"))
        self.calls.clear()
        self.clock("2026-11-03T21:00:00Z")
        tracker_deep.run(fetch=via("stdlib"))
        self.assertFalse(self.calls)
        del self.web["https://walled.example/zane-walker/"]
        self.clock("2026-11-04T21:00:00Z")
        tracker_deep.run(fetch=via("curl_cffi"))
        self.assertIn("https://walled.example/zane-walker/", [u for u, _ in self.calls])
        cur = json.loads(self.rows("SELECT cursor_json FROM deep_runs WHERE night = '2026-11-04'")[0]["cursor_json"])
        self.assertEqual((cur["blocked"], cur["backend"]), ({}, "curl_cffi"))

    def test_forms_and_variants(self):
        w = {"username": "zane", "aliases_json": json.dumps(["zanewalker", "Zane_Walker", "Zane Walker"]),
             "instagram": None, "x": None}
        with mock.patch.object(gate, "needles", return_value=["zanewalker"]):
            self.assertEqual(tracker_deep.forms(w), ["zane_walker"])
        self.assertEqual(tracker_deep.variants("zane_walker"), ["zane-walker", "zane_walker", "zanewalker"])
        self.assertEqual(tracker_deep.variants("zanewalker"), ["zanewalker"])

    def test_blocked_host_skipped_for_nights(self):
        wid = self.watch(self.tenant(), "zane_walker")
        self.web["https://walled.example/zane-walker/"] = (403, "")
        tracker_deep.run(fetch=self.fetch)
        cur = json.loads(self.rows("SELECT cursor_json FROM deep_runs WHERE watch_id = ?", wid)[0]["cursor_json"])
        self.assertEqual(cur["blocked"], {"walled.example": "2026-11-02"})
        self.calls.clear()
        self.clock("2026-11-03T21:00:00Z")
        tracker_deep.run(fetch=self.fetch)
        self.assertFalse([u for u, _ in self.calls if "walled" in u])

    def test_skips_unseeded_paused_and_off(self):
        t = self.tenant()
        self.watch(t, "zane_walker", seeded=False)
        self.watch(t, "zane_walker", paused=True, watch_id="w_p")
        self.site()
        self.assertEqual(tracker_deep.run(fetch=self.fetch)["watches"], 0)
        with mock.patch.dict(os.environ, TRACKER_DEEP="0"):
            self.assertEqual(tracker_deep.run(fetch=self.fetch), {"off": True})
        self.clock("2026-11-02T12:00:00Z")
        self.assertEqual(tracker_deep.run(fetch=self.fetch), {"outside_window": True})

    def test_claim_race_and_takeover(self):
        wid = self.watch(self.tenant(), "zane_walker")
        tok = tracker_deep.claim(wid, "2026-11-02", 600)
        self.assertTrue(tok)
        self.assertIsNone(tracker_deep.claim(wid, "2026-11-02", 600))
        self.clock("2026-11-02T21:20:00Z")
        tok2 = tracker_deep.claim(wid, "2026-11-02", 600)
        self.assertTrue(tok2 and tok2 != tok)
        self.assertFalse(tracker_deep.finish(wid, "2026-11-02", tok, "ok", None))
        self.assertTrue(tracker_deep.finish(wid, "2026-11-02", tok2, "ok", None))
        self.assertIsNone(tracker_deep.claim(wid, "2026-11-02", 0))

    def test_lost_claim_drops_results(self):
        wid = self.watch(self.tenant(), "zane_walker")
        self.site()
        real = self.fetch

        def steal(url, headers=None):
            with tdb.db() as c:
                c.execute("UPDATE deep_runs SET token = 'other' WHERE watch_id = ?", (wid,))
            return real(url, headers)
        tracker_deep.run(fetch=steal)
        self.assertEqual(self.leaks(wid), [])
        self.assertEqual(self.rows("SELECT status FROM deep_runs")[0]["status"], "running")

    def test_paused_mid_run_drops_results(self):
        wid = self.watch(self.tenant(), "zane_walker")
        self.site()
        real = self.fetch

        def pause(url, headers=None):
            with tdb.db() as c:
                c.execute("UPDATE watches SET paused = 1 WHERE watch_id = ?", (wid,))
            return real(url, headers)
        tracker_deep.run(fetch=pause)
        self.assertEqual(self.leaks(wid), [])

    def test_all_unanswered_is_failed(self):
        wid = self.watch(self.tenant(), "zane_walker")
        tracker_deep.run(fetch=lambda url, headers=None: (0, "", url))
        self.assertEqual(self.rows("SELECT status FROM deep_runs")[0]["status"], "failed")
        lane = self.rows("SELECT * FROM lane_state WHERE watch_id = ?", wid)[0]
        self.assertEqual((lane["state"], lane["reason"]), ("failed", "lane_failed"))

    def test_purge_deletes_deep_runs(self):
        wid = self.watch(self.tenant(), "zane_walker")
        tracker_deep.run(fetch=self.fetch)
        self.assertTrue(self.rows("SELECT * FROM deep_runs"))
        self.assertIn(("deep_runs", "watch_id"), tracker_purge.WATCH_TABLES)
        with tdb.db() as c:
            c.execute("UPDATE watches SET deleted_at = ?, purge_after = ? WHERE watch_id = ?",
                      ("2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z", wid))
        tracker_purge.run(tdb.now())
        self.assertFalse(self.rows("SELECT * FROM deep_runs"))

    def test_listing_pages_walked(self):
        wid = self.watch(self.tenant(), "zane_walker")
        listing = SITE + "/models/zane-walker/"
        self.leak(wid, listing)
        new = SITE + "/videos/77-zane-walker-new/"
        self.web[listing] = (200, page("Zane Walker", new, listing + "page/2/"))
        self.web[listing + "page/2/"] = (200, page("Zane Walker p2", SITE + "/videos/78-zane-walker-old/"))
        self.web[new] = self.web[SITE + "/videos/78-zane-walker-old/"] = (200, page("Zane Walker clip"))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual({r["url"] for r in self.leaks(wid)} - {listing},
                         {new, SITE + "/videos/78-zane-walker-old/"})

    def test_leakgallery_token_api(self):
        with open(tracker_lanes.MAP_FILE, "w", encoding="utf-8") as fh:
            json.dump({"leakgallery.com": {"method": "search", "check_url": "https://leakgallery.com/search/{name}"}}, fh)
        wid = self.watch(self.tenant(), "zane_walker")
        state = '<script id="ng-state" type="application/json">{"a":[{"username":"zane_walker"},{"username":"other"}]}</script>'
        self.web["https://leakgallery.com/search/zane_walker"] = (200, state)
        self.web["https://leakgallery.com/zane_walker"] = (200, '{"APP_TOKEN": "tok1"}')
        api = "https://api.leakgallery.com/profile/zane_walker{}?type=All&sort=MostRecent&tag=0"
        self.web[api.format("")] = (200, json.dumps({"medias": [{"id": 11}, {"id": 12}]}))
        self.web[api.format("/2")] = (200, json.dumps({"medias": []}))
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual([r["url"] for r in self.leaks(wid)],
                         ["https://leakgallery.com/zane_walker/11", "https://leakgallery.com/zane_walker/12"])
        self.assertEqual(dict(self.calls)[api.format("")]["X-App-Token"], "tok1")
        self.assertNotIn("https://leakgallery.com/other", dict(self.calls))

    def test_cross_domain_redirect_dropped(self):
        wid = self.watch(self.tenant(), "zane_walker")
        hits = self.site(1)
        self.web[hits[0]] = (200, page("zane walker set"), "https://other.example/videos/0-zane-walker-set/")
        self.assertEqual(tracker_deep.run(fetch=self.fetch)["admitted"], 0)
        self.assertEqual(self.leaks(wid), [])

    def test_leakgallery_api_redirect_not_trusted(self):
        with open(tracker_lanes.MAP_FILE, "w", encoding="utf-8") as fh:
            json.dump({"leakgallery.com": {"method": "search", "check_url": "https://leakgallery.com/search/{name}"}}, fh)
        wid = self.watch(self.tenant(), "zane_walker")
        state = '<script id="ng-state" type="application/json">{"a":[{"username":"zane_walker"}]}</script>'
        self.web["https://leakgallery.com/search/zane_walker"] = (200, state)
        self.web["https://leakgallery.com/zane_walker"] = (200, '{"APP_TOKEN": "tok1"}')
        api = "https://api.leakgallery.com/profile/zane_walker?type=All&sort=MostRecent&tag=0"
        self.web[api] = (200, json.dumps({"medias": [{"id": 11}]}), "https://cdn.leakgallery.com/x")
        tracker_deep.run(fetch=self.fetch)
        self.assertEqual(self.leaks(wid), [])

    def test_held_claim_is_incomplete(self):
        wid = self.watch(self.tenant(), "zane_walker")
        self.site(1)
        self.assertTrue(tracker_deep.claim(wid, "2026-11-02", 600))
        out = tracker_deep.run(fetch=self.fetch)
        self.assertEqual((out["watches"], out.get("incomplete")), (0, True))
        self.assertFalse(tracker_deep.run(fetch=self.fetch, watch_ids=["w_not_there"]).get("incomplete"))

    def test_cli_exit_code(self):
        import tracker_cli
        for out, rc in [({"incomplete": True}, 3), ({"locked": True}, 3), ({"watches": 1}, 0)]:
            with mock.patch.object(tracker_deep, "run", return_value=out), mock.patch("builtins.print"):
                self.assertEqual(tracker_cli.main(["deep"]), rc)

    def test_cli_lock(self):
        lock = open(tdb.path() + ".deep.lock", "a")
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.assertEqual(tracker_deep.run(fetch=self.fetch), {"locked": True})
        finally:
            lock.close()


class Tick(Base):
    def setUp(self):
        super().setUp()
        clean = dict(child=None, night=None, spawns=0, done=False, after=None, end=None, term=None)
        tracker_scheduler._deep.update(clean)
        self.addCleanup(tracker_scheduler._deep.update, clean)
        p = mock.patch.dict(os.environ, {"TRACKER_DEEP_AT": "20:00", "TRACKER_DAILY_AT": "04:00"})
        p.start()
        self.addCleanup(p.stop)
        self.popen = mock.Mock()
        self.popen.return_value.poll.return_value = None

    def tick(self, ts):
        return tracker_scheduler.deep_tick(tdb.parse(ts), self.popen)

    def test_spawns_one_child_in_window(self):
        self.assertFalse(self.tick("2026-11-02T19:59:00Z"))
        self.assertTrue(self.tick("2026-11-02T20:00:00Z"))
        cmd = self.popen.call_args[0][0]
        self.assertEqual(cmd[:3], ["nice", "-n", "10"])
        self.assertEqual(cmd[-2:], [os.path.join(tdb.HERE, "tracker_cli.py"), "deep"])
        self.assertFalse(self.tick("2026-11-02T20:01:00Z"))
        self.popen.return_value.poll.return_value = 0
        self.assertFalse(self.tick("2026-11-02T22:00:00Z"))
        self.assertEqual(self.popen.call_count, 1)
        self.popen.return_value.poll.return_value = None
        self.assertTrue(self.tick("2026-11-03T20:00:00Z"))

    def test_respawns_after_crash_capped(self):
        self.popen.return_value.poll.return_value = 1
        spawned = [self.tick(f"2026-11-02T2{i // 2}:{i % 2 * 30:02d}:00Z") for i in range(8)]
        self.assertEqual(spawned, [True, False, True, False, True, False, False, False])

    def test_respawn_waits_for_lease(self):
        self.assertTrue(self.tick("2026-11-02T20:00:00Z"))
        self.popen.return_value.poll.return_value = 3
        self.assertFalse(self.tick("2026-11-02T20:01:00Z"))
        self.assertFalse(self.tick("2026-11-02T20:14:00Z"))
        self.assertTrue(self.tick("2026-11-02T20:14:30Z"))
        self.assertEqual(self.popen.call_count, 2)

    def test_child_past_window_terminated_then_killed(self):
        self.assertTrue(self.tick("2026-11-02T20:00:00Z"))
        child = self.popen.return_value
        self.tick("2026-11-03T04:01:00Z")
        child.terminate.assert_not_called()
        self.tick("2026-11-03T04:02:00Z")
        child.terminate.assert_called_once()
        self.tick("2026-11-03T04:02:20Z")
        child.kill.assert_not_called()
        self.tick("2026-11-03T04:02:30Z")
        child.kill.assert_called_once()

    def test_flag_off(self):
        with mock.patch.dict(os.environ, TRACKER_DEEP="0"):
            self.assertFalse(self.tick("2026-11-02T21:00:00Z"))
        self.popen.assert_not_called()
