"""Regression tests for build_google_shots tile-source loading (NJC BUG B05)."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import build_google_shots as bgs


class _DummyBrowser:
    def new_page(self, **kwargs):
        return object()

    def close(self):
        pass


class _DummyPW:
    def __enter__(self):
        self.chromium = mock.Mock(launch=mock.Mock(return_value=_DummyBrowser()))
        return self

    def __exit__(self, *exc):
        return False


class TestBuildGoogleShotsSingleLoad(unittest.TestCase):
    def _run_main(self, gallery_ret, dir_ret):
        with tempfile.TemporaryDirectory() as td:
            cse_path = Path(td) / "cse.json"
            out_dir = Path(td) / "out"
            cse_path.write_text(json.dumps({
                "query": "miavale leaks",
                "google_total": 100,
                "sites": [{"domain": "example.test"}],
                "images": ["data:image/png;base64,AAA"],
            }), encoding="utf-8")
            argv = [
                "build_google_shots.py",
                "--cse", str(cse_path),
                "--out-dir", str(out_dir),
                "--image-queries", "1",
            ]
            buf = io.StringIO()
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(bgs, "sync_playwright", return_value=_DummyPW()),
                mock.patch.object(bgs, "shoot"),
                mock.patch.object(bgs, "tiles_from_gallery", return_value=gallery_ret) as m_gal,
                mock.patch.object(bgs, "tiles_from_images_dir", return_value=dir_ret) as m_dir,
                redirect_stdout(buf),
            ):
                bgs.main()
            return buf.getvalue(), m_gal.call_count, m_dir.call_count

    def test_curated_gallery_loaded_once(self):
        tile = [{"data": "data:image/jpeg;base64,X", "title": "t", "host": "example.test"}]
        out, n_gal, n_dir = self._run_main(tile, [])
        self.assertEqual(n_gal, 1)
        self.assertEqual(n_dir, 0)
        self.assertIn("from curated gallery, 1 tiles]", out)

    def test_images_dir_loaded_once(self):
        tile = [{"data": "data:image/jpeg;base64,Y", "title": "t", "host": "example.test"}]
        out, n_gal, n_dir = self._run_main([], tile)
        self.assertEqual(n_gal, 1)
        self.assertEqual(n_dir, 1)
        self.assertIn("from collect_images photos, 1 tiles]", out)

    def test_cse_fallback_loaded_once(self):
        out, n_gal, n_dir = self._run_main([], [])
        self.assertEqual(n_gal, 1)
        self.assertEqual(n_dir, 1)
        self.assertIn("from cse thumbnails, 1 tiles]", out)


if __name__ == "__main__":
    unittest.main()
