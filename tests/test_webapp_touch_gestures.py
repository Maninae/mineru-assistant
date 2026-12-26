"""Touch-gesture invariants for the web app (static checks on the shipped files).

Guards the phone gestures: the long-press menu and swipe-to-quote stay out of
native scrolling and only cancel the click after a gesture fired; Quote never
sends; bubbles drop iOS's own long-press only on touch screens; double-tap zoom
is off but pinch-zoom is not; the edge-swipe back reuses the on-screen button; the
interactive edge-swipe engine paints with translate/opacity only and honours reduced motion.
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"
EDGE_SWIPE_HARNESS = Path(__file__).resolve().parent / "js" / "edge_swipe_drag_harness.js"
NODE = shutil.which("node")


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


    def test_edge_swipe_engine_loads_before_its_callers(self):
        index_html = read("index.html")
        engine = index_html.index("/static/js/edge_swipe_drag.js")
        self.assertLess(engine, index_html.index("/static/js/chat_outer_pane.js"))
        self.assertLess(engine, index_html.index("/static/js/shell_edge_back.js"))
        self.assertIn("MineruEdgeSwipeDrag.track", read("js/chat_outer_pane.js"))
        self.assertIn("MineruEdgeSwipeDrag.track", read("js/shell_edge_back.js"))

    def test_mid_screen_swipes_use_the_shared_start_rules(self):
        index_html = read("index.html")
        rules = index_html.index("/static/js/swipe_anywhere_rules.js")
        self.assertLess(index_html.index("/static/js/edge_swipe_drag.js"), rules)
        self.assertLess(rules, index_html.index("/static/js/chat_outer_pane.js"))
        self.assertLess(rules, index_html.index("/static/js/shell_edge_back.js"))
        rules_js = read("js/swipe_anywhere_rules.js")
        for skipped in ("input", "textarea", "[contenteditable]", ".chat-selectable", ".chat-action-menu", ".chat-viewer"):
            self.assertIn(skipped, rules_js)
        self.assertIn("el.scrollLeft > 0", rules_js)   # a scrolled code block or table scrolls back first
        for caller in ("js/chat_outer_pane.js", "js/shell_edge_back.js"):
            caller_js = read(caller)
            self.assertIn("claimStart: false", caller_js)
            self.assertIn("anywhere.canStartAnywhere(event", caller_js)
            self.assertIn("allowLock: anywhere.anywhereLockAllowed", caller_js)
        self.assertIn("'.chat-composer'", read("js/chat_outer_pane.js"))

    def test_edge_swipe_engine_paints_composited_properties_only(self):
        engine_js = read("js/edge_swipe_drag.js")
        # translate (not transform): chat_viewport.js owns the chat view's inline transform.
        self.assertIn("style.translate =", engine_js)
        self.assertNotRegex(engine_js, r"style\.(transform|left|right|width|marginLeft)\s*=")
        self.assertIn("requestAnimationFrame", engine_js)
        self.assertIn("(prefers-reduced-motion: reduce)", engine_js)


def run_edge_swipe_scenario(scenario: str) -> dict:
    """Run one touch scenario of edge_swipe_drag.js under node and return its JSON report."""
    completed = subprocess.run([NODE, str(EDGE_SWIPE_HARNESS), str(STATIC_DIR / "js"), scenario],
                               capture_output=True, text=True, timeout=60, check=False)
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return json.loads(completed.stdout.strip().splitlines()[-1])


@unittest.skipIf(NODE is None, "node is not installed")
class EdgeSwipeDragBehaviourTests(unittest.TestCase):
    """edge_swipe_drag.js on a stub DOM with a fake clock (tests/js/edge_swipe_drag_harness.js)."""

    def assert_clean_end(self, report: dict, prepares: int = 1):
        # Every drag ends with its caller's restore() run exactly once and no inline paint left behind.
        self.assertEqual(report["restore"], prepares)
        self.assertEqual(report["finalFrontTranslate"], "")
        self.assertEqual(report["finalBackTranslate"], "")
        self.assertEqual(report["finalTransition"], "")
        self.assertFalse(report["frontClassLeft"])

    def test_past_the_line_completes_and_the_pane_follows_the_finger(self):
        report = run_edge_swipe_scenario("complete")
        self.assertEqual(report["midTranslate"], "200.0px 0")
        self.assertEqual(report["complete"], 1)
        self.assert_clean_end(report)

    def test_short_slow_release_springs_back(self):
        report = run_edge_swipe_scenario("spring_back")
        self.assertEqual(report["complete"], 0)
        self.assert_clean_end(report)

    def test_short_fast_flick_completes(self):
        report = run_edge_swipe_scenario("flick")
        self.assertEqual(report["complete"], 1)
        self.assert_clean_end(report)

    def test_navigation_that_does_not_land_still_cleans_up(self):
        self.assert_clean_end(run_edge_swipe_scenario("not_landed"))

    def test_second_finger_cancels_and_the_next_swipe_still_works(self):
        report = run_edge_swipe_scenario("second_finger")
        self.assertEqual(report["restoreAfterFirst"], 1)
        self.assertEqual(report["complete"], 1)
        self.assert_clean_end(report, prepares=2)

    def test_only_the_dragging_finger_decides_the_release(self):
        report = run_edge_swipe_scenario("other_finger_lifts")
        self.assertEqual(report["completeAfterOtherLift"], 0)
        self.assertEqual(report["complete"], 1)

    def test_hidden_page_cancels_the_drag(self):
        report = run_edge_swipe_scenario("page_hidden")
        self.assertEqual(report["complete"], 0)
        self.assert_clean_end(report)

    def test_reduced_motion_switches_at_once_without_drag_paint(self):
        report = run_edge_swipe_scenario("reduced_motion")
        self.assertEqual(report["prepare"], 0)
        self.assertEqual(report["completeInstant"], 1)

    # ---- mid-screen (unclaimed) starts: iOS 26's content-area back swipe ----

    def test_mid_screen_swipe_completes_without_claiming_the_touch(self):
        report = run_edge_swipe_scenario("anywhere_complete")
        self.assertFalse(report["startPrevented"])   # taps, long presses and scrolls start normally
        self.assertGreater(report["movesPrevented"], 0)   # once sideways, the page does not scroll too
        self.assertEqual(report["complete"], 1)
        self.assertFalse(report["scriptClickSwallowed"])   # the caller's own back-button click lands
        self.assertTrue(report["clickSwallowed"])   # the row or link under the finger does not open
        self.assertFalse(report["secondClickSwallowed"])
        self.assert_clean_end(report)

    def test_mid_screen_vertical_start_never_becomes_a_swipe(self):
        report = run_edge_swipe_scenario("anywhere_vertical_then_sideways")
        self.assertEqual(report["prepare"], 0)
        self.assertEqual(report["movesPrevented"], 0)

    def test_mid_screen_axis_rule_is_one_and_a_half_times(self):
        self.assertEqual(run_edge_swipe_scenario("anywhere_slope_inside")["complete"], 1)   # 15 px right, 9 down
        outside = run_edge_swipe_scenario("anywhere_slope_outside")   # 15 px right, 11 down
        self.assertEqual(outside["prepare"], 0)
        self.assertEqual(outside["movesPrevented"], 0)

    def test_mid_screen_tap_stays_a_tap(self):
        report = run_edge_swipe_scenario("anywhere_below_lock_distance")
        self.assertEqual(report["prepare"], 0)
        self.assertFalse(report["clickSwallowed"])

    def test_a_tap_right_after_a_drag_is_not_swallowed(self):
        self.assertFalse(run_edge_swipe_scenario("anywhere_tap_after_drag")["clickSwallowed"])

    def test_mid_screen_move_while_ios_already_scrolls_is_not_a_swipe(self):
        self.assertEqual(run_edge_swipe_scenario("anywhere_already_scrolling")["prepare"], 0)

    def test_mid_screen_swipe_is_off_while_pinch_zoomed(self):
        rules_js = read("js/swipe_anywhere_rules.js")
        self.assertIn("window.visualViewport.scale > ZOOMED_SCALE", rules_js)
        self.assertEqual(rules_js.count("pageIsZoomed()"), 3)   # defined, checked at start and at lock
        self.assertIn("lockDistancePx: 13", rules_js)   # past the bubble long press's 12 px give-up

    def test_mid_screen_long_press_then_move_is_not_a_swipe(self):
        self.assertEqual(run_edge_swipe_scenario("anywhere_held_then_moved")["prepare"], 0)

    def test_mid_screen_swipe_honours_the_callers_veto(self):
        self.assertEqual(run_edge_swipe_scenario("anywhere_lock_refused")["prepare"], 0)


if __name__ == "__main__":
    unittest.main()
