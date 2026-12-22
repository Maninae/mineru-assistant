"""Chat is the web app's landing view and its first tab (static checks on the shipped files)."""
import re
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"


class ChatLandingTests(unittest.TestCase):
    """Guards the chat-first shell: empty hash lands on chat, Chat is the first tab."""

    def test_router_lands_on_chat_for_empty_hash(self):
        router_source = (STATIC_DIR / "js" / "router.js").read_text()
        self.assertIn("const LANDING_STATE = { view: 'chat' };", router_source)
        self.assertIn("if (!raw || raw === '/') return { view: 'chat' };", router_source)
        # An explicit #inbox deep link still opens the inbox.
        self.assertIn("if (raw === 'inbox') return { view: 'inbox' };", router_source)

    def test_chat_is_first_tab_on_mobile_and_desktop(self):
        index_html = (STATIC_DIR / "index.html").read_text()
        mobile_tabs = re.findall(r'class="tab-button" data-tab="(\w+)"', index_html)
        sidebar_tabs = re.findall(r'class="sidebar-nav-btn" data-tab="(\w+)"', index_html)
        self.assertEqual(mobile_tabs[0], "chat")
        self.assertEqual(sorted(mobile_tabs), ["chat", "inbox", "library", "pulse"])
        self.assertEqual(sidebar_tabs[0], "chat")


if __name__ == "__main__":
    unittest.main()
