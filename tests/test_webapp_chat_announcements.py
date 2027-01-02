"""Messages from scripts in the web chat (`delivery` events, and `media` with origin "delivery").

Client side, under node on the stub DOM (tests/js/chat_delivery_harness.js): live and history draw the
same announcement row; it never groups with replies or another announcement; it changes no turn, lock,
mark or owner state, whatever its event carries; unparseable Markdown falls back to plain text; Copy and
Quote text has no backslash escapes; captions written before `meta.push` existed stay plain text.
Server side: the history route returns the event unchanged.
The push rule is covered by test_chat_push_notifier.py.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

import _app_test_setup  # noqa: F401
import chat_history_sources

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"
HARNESS = Path(__file__).resolve().parent / "js" / "chat_delivery_harness.js"
NODE = shutil.which("node")


@unittest.skipIf(NODE is None, "node is not installed")
class AnnouncementRowsUnderNode(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        completed = subprocess.run([NODE, str(HARNESS), str(STATIC_DIR / "js")],
                                   capture_output=True, text=True, timeout=60, check=False)
        if completed.returncode != 0:
            raise AssertionError(completed.stderr)
        cls.results = json.loads(completed.stdout)

    def test_live_and_history_draw_the_same_row(self):
        for name, live in self.results["live"].items():
            history = self.results["history"][name]
            self.assertEqual(live["rows"], [history] if history else [], name)
            self.assertEqual(live["added"], history is not None, name)

    def test_text_is_an_ungrouped_announcement_with_readable_copy_text(self):
        row = self.results["history"]["text"]
        self.assertEqual(row, {"kind": "markdown", "body": "**Done**\n\\- 3 of 4", "copy": "**Done**\n- 3 of 4",
                               "side": "", "origin": "delivery", "announcement": True, "grouped": False})

    def test_nothing_to_show_draws_nothing(self):
        self.assertIsNone(self.results["history"]["blank"])
        self.assertIsNone(self.results["history"]["no_body"])

    def test_unparseable_markdown_shows_as_plain_text(self):
        self.assertEqual(self.results["live"]["unparseable"]["rows"][0]["kind"], "plain")

    def test_captions_are_markdown_only_when_the_event_says_so(self):
        history = self.results["history"]
        self.assertEqual(history["new_photo"]["caption"],
                         {"text": "Maple *done*", "bubble": {"markdown": "Maple \\*done\\*"}})
        self.assertIsNone(history["old_photo"]["caption"])
        self.assertIsNone(history["bare_photo"]["caption"])

    def test_it_stands_apart_from_the_turn_around_it(self):
        between = self.results["between_replies"]
        self.assertEqual([row["announcement"] for row in between["rows"]], [False, True, False])
        self.assertEqual([row["grouped"] for row in between["rows"]], [False, False, False])
        self.assertEqual(between["turns"], ["turn-1"])
        self.assertTrue(between["live"])   # the running turn is still running
        self.assertEqual([row["grouped"] for row in self.results["two_in_a_row"]["rows"]], [False, False])

    def test_it_never_changes_chat_state(self):
        hostile = self.results["hostile"]
        self.assertEqual(len(hostile["rows"]), 1)
        self.assertEqual((hostile["touched"], hostile["turns"], hostile["live"]), ([], [], False))

    def test_readable_text_undoes_escapes_outside_code(self):
        readable = self.results["readable"]
        self.assertEqual(readable["escapes"], "Dailies *done* in a_\n- 3 [ok] <tag> \\ https://x.io/a_b.")
        self.assertEqual(readable["code_kept"], "`a\\*b` and\n```\n\\d+ <https://x.io>\n```\n*")
        self.assertEqual(readable["spaces"], "  indented")
        self.assertEqual(readable["markdown_kept"], "**bold** [docs](https://x.io) <b>")


class AnnouncementsInHistoryAndCache(unittest.TestCase):

    def test_the_history_route_returns_them(self):
        self.assertTrue(chat_history_sources.is_history_event({"type": "delivery", "origin": "delivery", "body": "x"}))

    def test_the_device_cache_keeps_them(self):
        cache = (STATIC_DIR / "js" / "chat_cache.js").read_text()
        known_types = cache[cache.index("KNOWN_TYPES"):cache.index("META_KEYS")]
        self.assertIn("'delivery'", known_types)

    def test_the_shell_loads_the_module_before_its_users(self):
        index = (STATIC_DIR / "index.html").read_text()
        module = index.index("chat_delivery_rows.js")
        self.assertLess(module, index.index("chat_history_rows.js"))
        self.assertLess(module, index.index("chat_events.js"))


if __name__ == "__main__":
    unittest.main()
