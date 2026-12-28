"""Appear motion for new chat rows (app/static/js/chat_appear.js).

Guards, under node: a live row rises exactly once (the pending row's echo re-appends the same
node), no motion under prefers-reduced-motion or on a hidden page, per-row FLIP offsets (only
rows that moved glide: a pending row below a new reply, rows above a top insert and a confirmed
send all hold still), a row already moving restarting from its drawn look, and the cases that must stay instant (a reader
scrolled up, a stale frame, a big batch, a jump taller than the scroller, a hidden page). The real chat_events.js appendRow animates only live rows (SSE, mirrored
Telegram), never replayed, catch-up, older-chunk or imported ones. Statically: catch-ups count
as history, and the thread clips so a moving row cannot change scroll metrics.
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"
HARNESS = Path(__file__).resolve().parent / "js" / "chat_appear_harness.js"
EVENTS_HARNESS = Path(__file__).resolve().parent / "js" / "chat_events_appear_harness.js"
NODE = shutil.which("node")


def read(relative_path: str) -> str:
    """Return the text of a shipped static file."""
    return (STATIC_DIR / relative_path).read_text()


def run_harness(harness: Path) -> dict:
    """Run a node harness against the shipped scripts and return its JSON result."""
    completed = subprocess.run([NODE, str(harness), str(STATIC_DIR / "js")],
                               capture_output=True, text=True, timeout=60, check=False)
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return json.loads(completed.stdout)


@unittest.skipIf(NODE is None, "node is not installed")
class ChatAppearMotionUnderNode(unittest.TestCase):
    """Behavior of MineruChatAppear against stub elements and a manual animation-frame queue."""

    @classmethod
    def setUpClass(cls):
        cls.results = run_harness(HARNESS)

    def test_live_row_rises_once_with_fade_and_small_rise(self):
        rise = self.results["rise_once"]
        self.assertEqual(rise["count"], 1)
        self.assertEqual(rise["keyframes"][0]["opacity"], 0)
        self.assertIn("translateY(", rise["keyframes"][0]["transform"])
        self.assertEqual(rise["keyframes"][1], {"opacity": 1, "transform": "none"})
        self.assertLessEqual(rise["duration"], 400)

    def test_motions_are_plain_animations_that_stay_on_the_compositor(self):
        self.assertNotIn("composite", read("js/chat_appear.js"))

    def test_reduced_motion_and_hidden_page_draw_instantly(self):
        for key in ("no_motion_reducedMotion", "no_motion_hidden"):
            with self.subTest(key):
                self.assertEqual(self.results[key], {"rowAnimations": 0, "glides": 0, "marked": True})

    def test_send_rows_glide_together_and_new_row_comes_up_with_them(self):
        send = self.results["send"]
        self.assertEqual((send["a"], send["b"]), ("translateY(60px)", "translateY(60px)"))
        # The new row's rise is replaced by one motion with the shift folded in (one plain animation per row).
        self.assertEqual(send["sent"], {"opacity": "0", "transform": "translateY(60px) translateY(10px) scale(0.96)"})
        self.assertTrue(send["sentRiseReplaced"])

    def test_only_rows_that_moved_glide(self):
        self.assertEqual(self.results["reply_above_pending"],
                         {"a": "translateY(80px)", "reply": None, "replyMotions": 1, "waiting": None})
        self.assertEqual(self.results["top_insert"], {"a": "translateY(50px)", "older": 0})
        self.assertEqual(self.results["offscreen_skipped"], {"far": 0, "a": "translateY(60px)"})

    def test_confirm_regroup_glides_rows_above_and_holds_the_confirmed_row(self):
        self.assertEqual(self.results["confirm_regroup"],
                         {"a": "translateY(-20px)", "b": "translateY(-20px)", "sent": None, "sentRises": 0})

    def test_overlapping_glide_starts_from_where_rows_are_drawn(self):
        self.assertEqual(self.results["overlap"],
                         {"firstCancelled": True, "second": "translateY(50px) matrix(1, 0, 0, 1, 0, 20)"})

    def test_scrolled_up_reader_and_stale_frame_do_not_glide(self):
        self.assertEqual(self.results["scrolled_up"], {"glides": 0})
        self.assertEqual(self.results["stale_frame"], {"glides": 0, "riseFinished": True})

    def test_big_batch_long_jump_and_hidden_page_settle_instantly(self):
        self.assertEqual(self.results["big_batch"], {"allFinished": True, "glides": 0})
        self.assertEqual(self.results["too_far"], {"glides": 0})
        self.assertEqual(self.results["hide_settles"], {"replyMotionFinished": True, "glideFinished": True})


@unittest.skipIf(NODE is None, "node is not installed")
class AppendRowGatingUnderNode(unittest.TestCase):
    """The shipped chat_events.js decides which appends may move."""

    @classmethod
    def setUpClass(cls):
        cls.results = run_harness(EVENTS_HARNESS)

    def test_live_rows_rise_including_mirrored_telegram(self):
        self.assertEqual(self.results["live"]["rise"], ["separator", "assistant:hi", "notice:/maple started"])
        self.assertEqual(self.results["telegram_live"]["rise"], ["separator", "telegram:tg"])

    def test_echo_measures_before_the_owner_row_changes(self):
        self.assertTrue(self.results["prepare_before_user_row"])
        self.assertEqual(self.results["user_msg_live"]["rise"], ["separator", "owner:echo"])

    def test_history_paths_never_reach_the_motion_module(self):
        for label in ("replaying", "older_fragment", "telegram_replaying", "imported"):
            with self.subTest(label):
                self.assertEqual(self.results[label], {"prepare": 0, "rise": []})


class ChatAppearWiring(unittest.TestCase):
    """Where the motion is allowed to start, and what keeps it from disturbing the scroll."""

    def test_script_loads_before_its_callers(self):
        index = read("index.html")
        appear = index.index("/static/js/chat_appear.js")
        self.assertLess(appear, index.index("/static/js/chat_owner_rows.js"))
        self.assertLess(appear, index.index("/static/js/chat_events.js"))

    def test_tail_and_catch_up_batches_replay_as_history(self):
        self.assertIn("deliver(data.events, { catchUp: true });", read("js/chat_stream.js"))
        self.assertIn("state.replaying = !!(options.initial || options.catchUp);", read("js/chat.js"))

    def test_optimistic_send_rises_and_restored_rows_do_not(self):
        owner_rows = read("js/chat_owner_rows.js")
        send_body = owner_rows[owner_rows.index("function sendText("):owner_rows.index("function rowForUserMsg(")]
        self.assertIn("Appear().rise(row);", send_body)
        restore_body = owner_rows[owner_rows.index("function restorePending("):]
        restore_body = restore_body[:restore_body.index("function resendRestored(")]
        self.assertNotIn("Appear()", restore_body)
        self.assertIn("row.mineruAppeared = true;", owner_rows[owner_rows.index("function rowForUserMsg("):])

    def test_thread_clips_so_motion_never_adds_scroll_overflow(self):
        css = read("css/chat_messages.css")
        # Both axes: the swipe-left time stamps wait past each row's right edge and must not widen it.
        self.assertRegex(css, re.compile(r"\.chat-thread\s*\{\s*overflow:\s*clip;\s*\}"))

    def test_bulk_render_paths_never_call_the_motion_module(self):
        for name in ("chat_boot.js", "chat_cache.js", "chat.js", "chat_history.js", "chat_history_rows.js"):
            with self.subTest(name):
                self.assertNotIn("MineruChatAppear", read("js/" + name))


if __name__ == "__main__":
    unittest.main()
