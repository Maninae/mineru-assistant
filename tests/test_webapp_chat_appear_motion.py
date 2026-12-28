"""Appear motion for new chat rows (app/static/js/chat_appear.js).

Guards, under node: a live row rises exactly once (the pending row's echo re-appends the same
node), no motion under prefers-reduced-motion or on a hidden page, the FLIP glide offset, and
the cases that must stay instant (a moved row only, a big catch-up, a jump taller than the
scroller). Statically: bulk renders never reach the motion code, and the thread clips so a
moving row cannot change scroll metrics.
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"
HARNESS = Path(__file__).resolve().parent / "js" / "chat_appear_harness.js"
NODE = shutil.which("node")


def read(relative_path: str) -> str:
    """Return the text of a shipped static file."""
    return (STATIC_DIR / relative_path).read_text()


@unittest.skipIf(NODE is None, "node is not installed")
class ChatAppearMotionUnderNode(unittest.TestCase):
    """Behavior of MineruChatAppear against stub elements and a manual animation-frame queue."""

    @classmethod
    def setUpClass(cls):
        completed = subprocess.run([NODE, str(HARNESS), str(STATIC_DIR / "js")],
                                   capture_output=True, text=True, timeout=60, check=False)
        if completed.returncode != 0:
            raise AssertionError(completed.stderr)
        cls.results = json.loads(completed.stdout)

    def test_live_row_rises_once_with_fade_and_small_rise(self):
        rise = self.results["rise_once"]
        self.assertEqual(rise["count"], 1)
        self.assertEqual(rise["keyframes"][0]["opacity"], 0)
        self.assertIn("translateY(", rise["keyframes"][0]["transform"])
        self.assertEqual(rise["keyframes"][1], {"opacity": 1, "transform": "none"})
        self.assertLessEqual(rise["duration"], 400)

    def test_reduced_motion_and_hidden_page_draw_instantly(self):
        for key in ("no_motion_reducedMotion", "no_motion_hidden"):
            with self.subTest(key):
                self.assertEqual(self.results[key], {"rowAnimations": 0, "glides": 0, "marked": True})

    def test_rows_above_glide_back_from_the_measured_shift(self):
        expected = {"from": "translateY(80px)", "to": "none"}
        self.assertEqual(self.results["glide"], {"log": expected, "pending": expected})

    def test_moved_row_big_batch_and_long_jump_do_not_glide(self):
        self.assertEqual(self.results["move_only"], {"glides": 0, "rowAnimations": 0})
        self.assertEqual(self.results["big_batch"], {"allFinished": True, "glides": 0})
        self.assertEqual(self.results["too_far"], {"glides": 0})


class ChatAppearWiring(unittest.TestCase):
    """Where the motion is allowed to start, and what keeps it from disturbing the scroll."""

    def test_script_loads_before_its_callers(self):
        index = read("index.html")
        appear = index.index("/static/js/chat_appear.js")
        self.assertLess(appear, index.index("/static/js/chat_owner_rows.js"))
        self.assertLess(appear, index.index("/static/js/chat_events.js"))

    def test_append_row_animates_only_live_appends(self):
        events = read("js/chat_events.js")
        self.assertIn("const live = !state.replaying && !state.logTarget && state.liveSeen;", events)
        self.assertIn("if (live) Appear().prepare();", events)
        self.assertIn("if (live) Appear().rise(row);", events)

    def test_optimistic_send_rises_and_restored_rows_do_not(self):
        owner_rows = read("js/chat_owner_rows.js")
        send_body = owner_rows[owner_rows.index("function sendText("):owner_rows.index("function rowForUserMsg(")]
        self.assertIn("Appear().rise(row);", send_body)
        restore_body = owner_rows[owner_rows.index("function restorePending("):]
        restore_body = restore_body[:restore_body.index("function resendRestored(")]
        self.assertNotIn("Appear()", restore_body)

    def test_thread_clips_so_motion_never_adds_scroll_overflow(self):
        css = read("css/chat_messages.css")
        self.assertRegex(css, re.compile(r"\.chat-thread\s*\{\s*overflow:\s*clip;\s*\}"))

    def test_bulk_render_paths_never_call_the_motion_module(self):
        for name in ("chat_boot.js", "chat_cache.js", "chat.js"):
            with self.subTest(name):
                self.assertNotIn("MineruChatAppear", read("js/" + name))


if __name__ == "__main__":
    unittest.main()
