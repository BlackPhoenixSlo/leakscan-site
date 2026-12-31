"""/media must apply its private-host block to redirect targets too, not only to the first URL."""
import http.server
import os
import threading

import pytest

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")

GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
       b"\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


@pytest.fixture
def site(monkeypatch):
    # Not at module level: ultra/ has modules named like app/'s, which other tests import.
    monkeypatch.syspath_prepend(ULTRA)
    import live_stream_site as L
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.headers["Host"].split(":")[0] + self.path)
            if self.path.startswith("/to/"):
                self.send_response(302)
                self.send_header("Location", targets[self.path[4:]])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/gif")
            self.send_header("Content-Length", str(len(GIF)))
            self.end_headers()
            self.wfile.write(GIF)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    targets = {
        "private": f"http://127.0.0.1:{port}/secret.gif",
        "twice": f"http://localhost:{port}/to/private",
        "public": f"http://localhost:{port}/ok.gif",
        "ftp": f"ftp://localhost:{port}/x.gif",
    }
    # "localhost" plays the public site; the raw IP stays blocked by the real guard.
    real = L._blocked_media_host
    monkeypatch.setattr(L, "_blocked_media_host", lambda h: h != "localhost" and real(h))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield L, f"http://localhost:{port}", hits
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("kind", ["private", "twice", "ftp"])
def test_redirect_to_a_blocked_target_is_never_fetched(site, kind):
    L, base, hits = site
    assert L.fetch_remote_thumb(f"{base}/to/{kind}", 0) == (None, None)
    assert not [h for h in hits if h.startswith("127.0.0.1")]


def test_redirect_to_a_public_image_still_works(site):
    L, base, _ = site
    assert L.fetch_remote_thumb(f"{base}/to/public", 0) == ("image/gif", GIF)
