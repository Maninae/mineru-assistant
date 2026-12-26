"""Mobile chat layout invariants (static checks on the shipped files).

Guards the Telegram-style phone layout: no tab bar in the chat, the keyboard test
that does not trust window.innerHeight (it shrinks with the keyboard in an installed
iOS app), the header "typing" line, and the header way out to the folder pane.
"""
import re
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"


class ChatMobileLayoutTests(unittest.TestCase):
    """Static guards on chat.css, chat_viewport.js, chat.js and index.html."""

    def test_chat_hides_the_tab_bar_on_mobile(self):
        chat_css = (STATIC_DIR / "css" / "chat.css").read_text()
        self.assertIn("html.chat-open .mobile-tabbar { display: none; }", chat_css)
        self.assertNotIn("var(--tabbar-height)", chat_css)

    def test_keyboard_test_uses_unfocused_baseline_not_inner_height(self):
        viewport_js = (STATIC_DIR / "js" / "chat_viewport.js").read_text()
        self.assertNotIn("window.innerHeight - vv.height", viewport_js)
        self.assertIn("baselineHeight - vv.height > KEYBOARD_MIN_HEIGHT_PX", viewport_js)
        # Sizing to the visual viewport is unconditional while focused.
        self.assertIn("viewElement.style.height = vv.height + 'px';", viewport_js)

    def test_header_typing_line_and_menu_button_exist(self):
        index_html = (STATIC_DIR / "index.html").read_text()
        self.assertRegex(index_html, r'id="chat-header-typing"[^>]*hidden')
        self.assertIn('id="chat-menu"', index_html)
        self.assertIn('/static/js/chat_outer_pane.js', index_html)
        self.assertNotIn('chat-typing-slot', index_html)

    def test_typing_line_is_driven_by_turn_state(self):
        chat_js = (STATIC_DIR / "js" / "chat.js").read_text()
        self.assertIn("$('chat-header-typing')", chat_js)
        self.assertIn("R().setStatusLive(turn.statusEl, running)", (STATIC_DIR / "js" / "chat_events.js").read_text())

    def test_edge_swipe_only_in_standalone_app(self):
        outer_js = (STATIC_DIR / "js" / "chat_outer_pane.js").read_text()
        self.assertTrue(re.search(r"isStandaloneApp\(\) && touch\.clientX <= EDGE_ZONE_PX", outer_js))

    def test_list_drag_or_tap_dismisses_keyboard(self):
        viewport_js = (STATIC_DIR / "js" / "chat_viewport.js").read_text()
        self.assertIn("attachKeyboardDismiss(scroller,", viewport_js)
        dismiss_body = viewport_js.split("function attachKeyboardDismiss", 1)[1].split("\n  }\n", 1)[0]
        # Downward finger drag only (towards older messages).
        self.assertIn("dy >= DISMISS_DRAG_MIN_PX", dismiss_body)
        # Passive listeners only: native scrolling, links and buttons keep working.
        self.assertNotIn(".preventDefault(", dismiss_body)
        self.assertEqual(dismiss_body.count("{ passive: true }"), dismiss_body.count("addEventListener("))
        # Taps on controls keep their meaning; the tap that stops a flick never dismisses.
        self.assertIn("'button, a, summary", viewport_js)
        self.assertIn("SCROLL_STOP_WINDOW_MS", dismiss_body)

if __name__ == "__main__":
    unittest.main()
