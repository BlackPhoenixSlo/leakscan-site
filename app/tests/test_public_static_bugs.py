"""Regression tests for /app/ legacy UI bugs B06, B07, B08 (NJC BUG)."""
import pathlib
import re
import unittest

STATIC = pathlib.Path(__file__).resolve().parent.parent / "public_static"
APP_JS = STATIC / "app.js"
STYLES_CSS = STATIC / "styles.css"


class TestPublicStaticBugs(unittest.TestCase):
    def test_b06_wire_share_button_called_once(self):
        src = APP_JS.read_text(encoding="utf-8")
        # Exclude the function definition itself; only one call site (DOMContentLoaded) should exist.
        calls = re.findall(r"(?<!function )\bwireShareButton\s*\(", src)
        self.assertEqual(len(calls), 1, f"expected 1 wireShareButton() call, found {len(calls)}")

    def test_b07_results_head_found_and_clear_compound_selectors(self):
        css = STYLES_CSS.read_text(encoding="utf-8")
        self.assertIn(".results-head.found .big", css)
        self.assertIn(".results-head.clear .big", css)
        self.assertNotIn(".results-head .found .big", css)
        self.assertNotIn(".results-head .clear .big", css)

    def test_b08_live_scaffold_stat_cards_use_s_class(self):
        src = APP_JS.read_text(encoding="utf-8")
        m = re.search(r"function _liveScaffold\b.*?\n\}", src, re.S)
        self.assertIsNotNone(m, "_liveScaffold not found")
        body = m.group(0)
        self.assertNotIn('<div class="sub">', body)
        self.assertEqual(body.count('<div class="s">'), 4)


if __name__ == "__main__":
    unittest.main()
