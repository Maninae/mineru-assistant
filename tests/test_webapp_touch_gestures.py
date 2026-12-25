"""Touch-gesture invariants for the web app (static checks on the shipped files).

Guards the phone gestures: the long-press menu and swipe-to-quote stay out of
native scrolling and only cancel the click after a gesture fired; Quote never
sends; bubbles drop iOS's own long-press only on touch screens; double-tap zoom
is off but pinch-zoom is not; the edge-swipe back reuses the on-screen button.
"""
import re
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"


def read(relative_path: str) -> str:
    """Return the text of a shipped static file."""
    return (STATIC_DIR / relative_path).read_text()


class TouchGestureTests(unittest.TestCase):
    """Static guards on touch.css, chat_bubble_actions.js, shell_edge_back.js and index.html."""

    def test_new_files_are_loaded(self):
        index_html = read("index.html")
        self.assertIn('/static/css/touch.css', index_html)
        self.assertIn('/static/js/chat_bubble_actions.js', index_html)
        self.assertIn('/static/js/shell_edge_back.js', index_html)
        # Bubble actions must load before the coordinator that attaches them.
        self.assertLess(index_html.index('chat_bubble_actions.js'), index_html.index('/static/js/chat.js'))

    def test_bubble_touchstart_and_touchmove_are_passive(self):
        actions_js = read("js/chat_bubble_actions.js")
        for event_name in ("touchstart", "touchmove"):
            block = actions_js.split("scroller.addEventListener('%s'" % event_name, 1)[1].split("\n    }, {", 1)[1]
            self.assertTrue(block.startswith(" passive: true }"), event_name)

    def test_click_is_cancelled_only_after_a_gesture(self):
        actions_js = read("js/chat_bubble_actions.js")
        touchend = actions_js.split("scroller.addEventListener('touchend'", 1)[1].split("}, { passive: false });", 1)[0]
        # Each preventDefault sits after the fired / swiping check, never unconditionally at the top.
        self.assertLess(touchend.index("if (current.fired)"), touchend.index("event.preventDefault()"))
        self.assertIn("if (!current.swiping) return;", touchend)

    def test_quote_fills_the_composer_and_never_sends(self):
        actions_js = read("js/chat_bubble_actions.js")
        self.assertIn("input.dispatchEvent(new Event('input', { bubbles: true }));", actions_js)
        self.assertNotRegex(actions_js, r"\.submit\(|requestSubmit|/api/")
        self.assertIn("return !input.hidden && !input.disabled;", actions_js)

    def test_native_selection_is_dropped_only_on_touch_screens(self):
        touch_css = read("css/touch.css")
        touch_block = touch_css.split("@media (hover: none) and (pointer: coarse) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("user-select: none", touch_block)
        self.assertIn(".chat-bubble.chat-selectable", touch_block)
        outside = touch_css.replace(touch_block, "")
        self.assertNotIn("user-select: none", outside)

    def test_double_tap_zoom_off_pinch_zoom_kept(self):
        touch_css = read("css/touch.css")
        manipulation_rule = touch_css.split("{ touch-action: manipulation; }", 1)[0].rsplit("*/", 1)[1]
        # WebKit resets touch-action at each scroller, so every scroller must repeat it.
        for selector in ("html", ".chat-scroll", ".list-body", ".reader-body", ".feed-groups"):
            self.assertIn(selector, manipulation_rule)
        viewport_meta = re.search(r'<meta name="viewport" content="([^"]+)"', read("index.html")).group(1)
        self.assertNotIn("user-scalable=no", viewport_meta)
        self.assertNotIn("maximum-scale", viewport_meta)

    def test_edge_back_reuses_the_on_screen_back_button(self):
        edge_js = read("js/shell_edge_back.js")
        # The claiming (non-passive) listener exists only in the home-screen app, on the two columns.
        self.assertIn("if (!isStandaloneApp()) return;", edge_js)
        self.assertNotRegex(edge_js, r"document\.addEventListener\('touchstart', function \(event\)")
        self.assertIn("if (back) back.click();", edge_js)
        self.assertNotIn("history.back", edge_js)
        self.assertIn("shell.classList.contains('chat-active')", edge_js)


if __name__ == "__main__":
    unittest.main()
