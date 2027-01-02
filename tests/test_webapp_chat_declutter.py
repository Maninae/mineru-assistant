"""Web chat declutter: times behind a swipe, the copy icon, open step lines, compact typing mode,
no native selection in the list, and photo + caption as one capped bubble.

Under node (tests/js/*_harness.js on stub DOMs):
- chat_time_reveal.js: only a clearly leftward drag locks, follows a capped rubber band, cancels its
  moves (no simultaneous scroll), swallows the click, and springs back; never from the edge strips
  (the right one only in a Safari tab), a rested press, an open menu, a selection, a field, two
  fingers, a desktop pointer, or content that can still scroll sideways; a hidden page resets.
- chat_step_lines.js: every label Landline emits today maps to a kind, a plain label and a short
  detail; consecutive same steps merge; the render module's block is always open.
- chat_media_render.js: photos sit in one card with the caption; a single photo's box is 4:5 to 3:1
  from stored dimensions; a taller photo is shown whole over a blurred copy (never cropped).
Statically: no time inside the meta line, the copy icon's label and 44 pt target, the selection
scope, compact typing mode staying out of chat_viewport.js's sizing, and the script order.
"""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"
HARNESS_DIR = Path(__file__).resolve().parent / "js"
NODE = shutil.which("node")


def read(relative_path: str) -> str:
    """Return the text of a shipped static file."""
    return (STATIC_DIR / relative_path).read_text()


def run_harness(name: str) -> dict:
    """Run one node harness against the shipped scripts and return its JSON result."""
    completed = subprocess.run([NODE, str(HARNESS_DIR / name), str(STATIC_DIR / "js")],
                               capture_output=True, text=True, timeout=60, check=False)
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return json.loads(completed.stdout)


def css_block(css: str, opener: str) -> str:
    """The body of the first `opener { ... }` block (one nesting level, as in our media queries)."""
    start = css.index(opener) + len(opener)
    depth, index = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(css[index], 0)
        index += 1
    return css[start:index - 1]


@unittest.skipIf(NODE is None, "node is not installed")
class TimeRevealGestureUnderNode(unittest.TestCase):
    """chat_time_reveal.js against stub elements and a manual animation-frame queue."""

    @classmethod
    def setUpClass(cls):
        cls.results = run_harness("chat_time_reveal_harness.js")

    def test_rubber_band_follows_the_finger_then_caps(self):
        rubber = self.results["rubber"]
        self.assertEqual(rubber["at10"], 10)          # 1:1 at first
        self.assertEqual(rubber["at38"], 38)
        self.assertLess(rubber["at64"], 64)           # resisting near the cap
        self.assertLessEqual(rubber["at1000"], rubber["max"])
        self.assertGreaterEqual(rubber["max"], 60)
        self.assertLessEqual(rubber["max"], 70)
        self.assertTrue(rubber["monotonic"])

    def test_leftward_drag_reveals_blocks_scroll_swallows_click_and_springs_back(self):
        drag = self.results["left_drag"]
        self.assertTrue(drag["firstMovePrevented"])
        self.assertTrue(drag["midRevealing"])
        self.assertLess(drag["maxOffset"], -55)
        self.assertGreaterEqual(drag["maxOffset"], -64)
        self.assertTrue(drag["endPrevented"])
        self.assertTrue(drag["settling"])
        self.assertEqual(drag["releasedTo"], "0px 0")
        self.assertEqual(drag["afterSettle"],
                         {"revealing": False, "settling": False, "translate": "", "pendingTranslate": ""})
        # Pending sends (just sent, or failed) slide with the log, so the newest time shows too.
        self.assertEqual(drag["midPendingTranslate"], drag["midTranslate"])

    def test_other_touches_are_left_alone(self):
        for key in ("uncancelable", "vertical_drag", "right_drag", "diagonal_drag", "left_edge_start", "right_edge_tab",
                    "rested_press", "menu_open", "selection_active", "two_fingers", "desktop",
                    "wide_code_not_at_end", "field_start"):
            with self.subTest(key):
                drag = self.results[key]
                self.assertFalse(drag["anyMovePrevented"])
                self.assertFalse(drag["midRevealing"])
                self.assertFalse(drag["endPrevented"])   # taps and links keep working
                self.assertEqual(drag["maxOffset"], 0)

    def test_right_edge_is_free_in_the_home_screen_app_and_scrolled_code_hands_over(self):
        for key in ("right_edge_app", "wide_code_at_end"):
            with self.subTest(key):
                self.assertTrue(self.results[key]["midRevealing"])

    def test_new_drag_during_spring_back_keeps_its_offset(self):
        redrag = self.results["redrag_during_spring"]
        self.assertTrue(redrag["revealing"])
        self.assertNotEqual(redrag["translate"], "0px 0")

    def test_hidden_page_and_missing_transitionend_still_settle(self):
        self.assertEqual(self.results["hidden_resets"], {"before": True, "after": False, "translate": ""})
        self.assertEqual(self.results["fallback_settles"], {"revealing": False, "translate": ""})


@unittest.skipIf(NODE is None, "node is not installed")
class StepLinesUnderNode(unittest.TestCase):
    """chat_step_lines.js and chat_render.js's step block on the stub DOM."""

    @classmethod
    def setUpClass(cls):
        cls.results = run_harness("chat_step_lines_harness.js")

    def test_landline_labels_become_kind_label_and_detail(self):
        expected = {
            "shell": ("shell", "Shell", "git status"),
            "read_memory": ("read", "Read", "2026-12-27.md"),
            "image": ("image", "Reading image", ""),
            "skill": ("skill", "Skill", "systematic-debugging"),
            "slash_skill": ("skill", "Skill", "commit"),
            "subagent": ("agent", "Subagent", "Check the disk"),
            "subagent_bare": ("agent", "Subagent", ""),
            "edit": ("edit", "Edit", "chat.js"),
            "write": ("edit", "Write", "x.md"),
            "web_search": ("web", "Web search", "iOS swipe timestamps"),
            "web_fetch": ("web", "Web", "support.apple.com"),
            "grep": ("search", "Search files", "TODO"),
            "unknown": ("other", "Something new", "detail"),
            "hostile": ("other", "Step", ""),
            "empty": ("other", "Step", ""),
        }
        for key, (kind, label, detail) in expected.items():
            with self.subTest(key):
                got = self.results["described"][key]
                self.assertEqual((got["kind"], got["label"], got["detail"]), (kind, label, detail))

    def test_consecutive_same_steps_merge_with_counts(self):
        self.assertEqual(self.results["merged"], [
            {"kind": "shell", "label": "Shell", "count": 4, "detail": "a, b"},
            {"kind": "read", "label": "Read", "count": 1, "detail": "y.md"},
            {"kind": "shell", "label": "Shell", "count": 1, "detail": "c"},
        ])

    def test_item_is_glyph_label_count_detail(self):
        parts = self.results["item"]["parts"]
        self.assertEqual([p["cls"] for p in parts],
                         ["chat-step-glyph", "chat-status-label", "chat-status-repeat", "chat-status-detail code"])
        self.assertEqual([p["text"] for p in parts[1:]], ["Shell", "\u00d73", "git status"])
        self.assertEqual([p["cls"] for p in self.results["plain"]["parts"]], ["chat-step-glyph", "chat-status-label"])

    def test_block_is_always_open_and_merges_across_batches(self):
        group = self.results["group"]
        self.assertNotEqual(group["tag"], "DETAILS")
        self.assertEqual(group["role"], "group")
        self.assertEqual(group["items"], [["", "Shell", "\u00d72", "one, two"], ["", "Web", "example.com"]])
        self.assertTrue(group["live"])


@unittest.skipIf(NODE is None, "node is not installed")
class PhotoCardUnderNode(unittest.TestCase):
    """chat_media_render.js photo rows: one card, capped aspect, top crop."""

    @classmethod
    def setUpClass(cls):
        cls.results = run_harness("chat_media_card_harness.js")

    def test_photo_and_caption_share_one_card(self):
        row = self.results["portrait_caption"]
        self.assertEqual(row["rowChildren"][0], "chat-media-card owner-card has-caption")
        self.assertEqual(row["cardChildren"], ["chat-bubble chat-media-bubble chat-photo-grid",
                                               "chat-bubble owner-bubble chat-caption"])
        self.assertEqual(self.results["assistant_event"]["cardChildren"][1], "chat-bubble assistant-bubble chat-caption")

    def test_single_photo_box_is_4_5_to_3_1_and_reserved_before_load(self):
        self.assertEqual(self.results["portrait_caption"]["tileAspects"], ["0.8"])
        self.assertEqual(self.results["within_4_5"]["tileAspects"], ["0.8"])
        self.assertAlmostEqual(float(self.results["wide_no_caption"]["tileAspects"][0]), 2000 / 900)
        self.assertEqual(self.results["panorama"]["tileAspects"], ["3"])
        self.assertAlmostEqual(float(self.results["unknown_size"]["tileAspects"][0]), 4 / 3)

    def test_taller_than_4_5_is_shown_whole_over_a_blurred_copy(self):
        portrait = self.results["portrait_caption"]
        self.assertEqual(portrait["letterboxed"], [True])
        self.assertEqual(portrait["tileChildren"], [["chat-photo-backdrop", "chat-photo-img"]])
        self.assertEqual(portrait["tallImages"], [False])   # never cropped, so no top anchoring
        for key in ("within_4_5", "wide_no_caption", "unknown_size"):
            with self.subTest(key):
                self.assertEqual(self.results[key]["letterboxed"], [False])
        self.assertEqual(self.results["panorama"]["letterboxed"], [True])   # wider than 3:1: whole, never cropped
        self.assertEqual(self.results["backdrop_mirrors_photo"],
                         {"calls": [["chat-photo-img", "chat-photo-backdrop"]], "hidden": "true", "before": True})
        queue = read("js/chat_media_queue.js")
        mirror = queue[queue.index("function mirrorPhoto("):queue.index("function currentSource(")]
        self.assertIn("const url = ownedUrlByElement.get(img);", mirror)   # only the URL the queue handed out
        self.assertNotIn("getAttribute", mirror)
        self.assertEqual(self.results["unknown_tall_on_load"], {"aspect": str(4 / 3), "letterbox": True})
        css = read("css/chat_media.css")
        self.assertIn(".chat-photo-tile.letterbox .chat-photo-img { position: relative; object-fit: contain; }", css)
        self.assertIn('.chat-photo-grid[data-count="1"] .chat-photo-img { object-fit: contain; }', css)
        backdrop = css_block(css, ".chat-photo-backdrop {")
        self.assertIn("filter: blur(var(--chat-letterbox-blur))", backdrop)
        # Reaches 3 blur radii past the tile edge, so the blur's own soft edge is clipped away.
        self.assertIn("inset: calc(-3 * var(--chat-letterbox-blur));", backdrop)
        self.assertNotIn("transform", backdrop)

    def test_letterbox_tile_paints_in_its_own_layer(self):
        """Without it WebKit drew a black square over the header once a letterboxed photo scrolled partly away."""
        tile = css_block(read("css/chat_media.css"), ".chat-photo-tile.letterbox {")
        self.assertIn("transform: translateZ(0);", tile)

    def test_grid_tiles_letterbox_only_very_tall_photos(self):
        self.assertEqual(self.results["screenshot_pair"]["letterboxed"], [True, False])
        self.assertEqual(self.results["two_photos"]["letterboxed"], [False, False])
        self.assertEqual(self.results["two_photos"]["tallImages"], [True, False])   # mild crop, from the top
        # A 3:4 photo in the 2:1 first tile of three would keep 37% of itself: letterboxed. The square ones crop.
        self.assertEqual(self.results["three_portraits"]["letterboxed"], [True, False, False])

    def test_card_corners_and_mark_placement(self):
        css = read("css/chat_media.css")
        # Must out-rank `.chat-row.owner .chat-photo-grid` (0,3,0), or a notch shows above the caption.
        self.assertIn(".chat-row .chat-media-card > .chat-bubble.chat-media-bubble { width: 100%; border-radius: 0; }", css)
        # The delivery mark sits beside the card, so the row never grows or shrinks with it.
        self.assertIn(".chat-row.owner.has-media:has(> .chat-media-card):not(.failed) {", css)


class DeclutterStaticChecks(unittest.TestCase):
    """Shipped markup, scripts and styles."""

    def test_meta_line_has_no_time_and_rows_carry_a_stamp(self):
        render = read("js/chat_render.js")
        build_meta = render[render.index("function buildMeta("):render.index("function attachStamp(")]
        self.assertNotIn("time", build_meta.split("{", 1)[1].split("}", 1)[0])
        self.assertIn("attachStamp(row, tsSeconds);", render)
        css = read("css/chat_messages.css")
        stamp = css_block(css, ".chat-stamp {")
        self.assertIn("left: 100%;", stamp)
        self.assertIn("opacity: 0;", stamp)   # still in the accessibility tree
        self.assertRegex(css, r"\.chat-thread\s*\{\s*overflow:\s*clip;\s*\}")

    def test_copy_is_a_labelled_icon_with_a_44pt_target(self):
        render = read("js/chat_render.js")
        self.assertNotIn("el('button', 'chat-copy', 'Copy')", render)
        self.assertIn("copy: 'Copy', done: 'Copied'", render)
        self.assertIn("setAttribute('aria-label', COPY_LABELS[state])", render)
        css = css_block(read("css/chat_messages.css"), ".chat-copy {")
        size = int(re.search(r"width: (\d+)px", css).group(1))
        inset = int(re.search(r"\.chat-copy::after \{[^}]*inset: -(\d+)px", read("css/touch.css")).group(1))
        self.assertGreaterEqual(size + 2 * inset, 44)

    def test_failed_send_keeps_retry_visible_in_a_group(self):
        self.assertIn(".chat-row.failed.grouped > .chat-meta { display: flex; }", read("css/chat_messages.css"))

    def test_native_selection_is_off_in_the_whole_chat_on_touch_screens(self):
        touch = css_block(read("css/touch.css"), "@media (hover: none) and (pointer: coarse) {")
        off = touch[:touch.index("-webkit-user-select: none;")]
        for selector in ("html.chat-open body", ".chat-view", ".chat-action-menu"):
            self.assertIn(selector, off)
        for prop in ("-webkit-touch-callout: none;", "-webkit-tap-highlight-color: transparent;"):
            self.assertIn(prop, touch)
        self.assertIn(".chat-bubble.chat-selectable *", touch)
        self.assertRegex(touch, r"\.chat-view textarea,\s*\.chat-view input \{\s*-webkit-user-select: text;")

    def test_left_drag_no_longer_quotes(self):
        actions = read("js/chat_bubble_actions.js")
        for gone in ("SWIPE_REPLY_MIN_PX", "chat-reply-armed", "chat-swiping"):
            self.assertNotIn(gone, actions)
        self.assertNotIn("chat-reply-armed", read("css/touch.css"))

    def test_compact_typing_mode_only_changes_chrome(self):
        chat_css = read("css/chat.css")
        compact = chat_css[chat_css.index("---- compact typing mode"):]
        compact = css_block(compact, "@media (max-width: 899px) {")
        self.assertIn("html.chat-kb .chat-header", compact)
        self.assertIn("html.chat-kb .chat-composer", compact)
        self.assertNotIn(".chat-view", compact)          # chat_viewport.js owns its height and transform
        self.assertNotIn("chat-row", compact)            # row gaps stay, a scrolled-up reader does not shift
        menu_height = int(re.search(r"html\.chat-kb \.chat-menu \{ height: (\d+)px", compact).group(1))
        spill = int(re.search(r"html\.chat-kb \.chat-menu::after \{[^}]*inset: -(\d+)px 0", compact).group(1))
        self.assertGreaterEqual(menu_height + 2 * spill, 44)

    def test_reduced_motion_drops_the_overshoot(self):
        css = read("css/chat_messages.css")
        reduced = css_block(css, "@media (prefers-reduced-motion: reduce) {")
        settle = reduced[reduced.index("chat-reveal-settling"):]
        settle = settle[:settle.index("}")]
        self.assertIn("ease-out", settle)
        self.assertNotIn("cubic-bezier", settle)   # no overshoot
        self.assertIn("cubic-bezier", css[:css.index("@media (prefers-reduced-motion")])

    def test_script_order_and_wiring(self):
        index = read("index.html")
        self.assertLess(index.index("/static/js/chat_step_lines.js"), index.index("/static/js/chat_render.js"))
        self.assertLess(index.index("/static/js/chat_bubble_actions.js"), index.index("/static/js/chat_time_reveal.js"))
        self.assertLess(index.index("/static/js/chat_time_reveal.js"), index.index("/static/js/chat.js\""))
        chat = read("js/chat.js")
        attach = chat[chat.index("window.MineruChatTimeReveal.attach("):]
        attach = attach[:attach.index("});")]
        # Both layers move: the confirmed log and the pending sends below it.
        self.assertIn("$('chat-log')", attach)
        self.assertIn("$('chat-pending')", attach)
        self.assertIn("state.timeReveal.reset();", chat)


if __name__ == "__main__":
    unittest.main()
