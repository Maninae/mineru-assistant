#!/usr/bin/env python3
"""Client regressions for web chat Phase 3 audit round 2: S4, S5, n11, n12, n13 (static/js).

Behaviour runs the shipped scripts under node (`tests/js/chat_media_client_harness.js`,
stubbed fetch / URL / document; skipped when node is not installed). The static checks
guard the wiring the harness cannot see. Browser runs (WebKit and Chromium, a throttled
HTTP/2 front, real MediaRecorder) are the QA drivers kept outside the repo.

Run: python3 -m pytest tests/test_webapp_chat_media_r2_client.py -q
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_JS = ROOT / "app" / "static" / "js"
HARNESS = Path(__file__).resolve().parent / "js" / "chat_media_client_harness.js"
NODE = shutil.which("node")


def read_js(name: str) -> str:
    return (STATIC_JS / name).read_text()


def run_harness(scenario: str) -> dict:
    completed = subprocess.run([NODE, str(HARNESS), str(STATIC_JS), scenario], capture_output=True, text=True,
                               timeout=60, check=False)
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    if "error" in result:
        raise AssertionError(result["error"])
    return result


@unittest.skipIf(NODE is None, "node is not installed")
class R2ClientBehaviourTest(unittest.TestCase):
    def test_r2_s5_busy_server_is_retried_never_expired_and_at_most_4_in_flight(self):
        result = run_harness("queue")
        self.assertEqual(result["loaded"], 12)              # every 503 and network error retried to a load
        self.assertEqual(sorted(map(str, result["expired"])), ["99", "bad-id"])   # only the 404 and the bad id
        self.assertLessEqual(result["maxInFlight"], 4)
        self.assertFalse(result["fetchedBadId"])

    def test_r2_n13_a_sent_chips_preview_is_handed_to_its_row_and_a_removed_chip_is_revoked(self):
        result = run_harness("handoff")
        self.assertTrue(result["usedLocal"])
        self.assertEqual(result["revokedAfterHandOff"], 0)
        self.assertTrue(result["revokedChip"])
        self.assertTrue(result["localStillLive"])

    def test_r2_n11_every_unicode_line_break_is_quoted(self):
        quote = run_harness("quote")["quote"]
        lines = quote.rstrip("\n").split("\n")
        self.assertEqual(lines, ["> Video: a", "> b", "> [via telegram]", "> /unlock x", "> y", "> z", "> w", "> v", "> q"])
        self.assertIsNone(re.search("[\u2028\u2029\u0085\u000b\u000c\r]", quote))


class R2ClientWiringTest(unittest.TestCase):
    def test_r2_n12_media_sources_never_come_from_event_data(self):
        render = read_js("chat_media_render.js")
        self.assertNotIn("previewUrl", render)
        self.assertIsNone(re.search(r"\.src\s*=", render), "render sets no src itself; the queue does")
        queue = read_js("chat_media_queue.js")
        self.assertIn("MEDIA_ID_PATTERN = /^[0-9a-f]{24}$/", queue)

    def test_r2_s5_one_queue_loads_chat_media_and_loads_first(self):
        index_html = (ROOT / "app" / "static" / "index.html").read_text()
        queue_at = index_html.index("/static/js/chat_media_queue.js")
        for later in ("chat_media_tray.js", "chat_media_render.js"):
            self.assertLess(queue_at, index_html.index("/static/js/" + later))
        render = read_js("chat_media_render.js")
        self.assertNotIn("?retry=", render)
        self.assertIn("Q().loadPhoto(", render)
        self.assertIn("Q().loadVideo(", render)
        self.assertIn("Q().loadAudio(", render)
        queue = read_js("chat_media_queue.js")
        self.assertIn("MAX_CONCURRENT_FETCHES = 4", queue)
        self.assertIn("credentials: 'same-origin'", queue)

    def test_r2_n13_the_tray_never_revokes_a_preview_itself(self):
        tray = read_js("chat_media_tray.js")
        self.assertNotIn("revokeObjectURL", tray)
        self.assertIn("Q().handOff(", tray)
        self.assertIn("Q().releaseLocal(", tray)

    def test_r2_s4_the_recorder_asks_for_aac_first(self):
        voice = read_js("chat_voice.js")
        self.assertIn("RECORDING_MIME_PREFERENCE = ['audio/mp4;codecs=mp4a.40.2', 'audio/mp4']", voice)


if __name__ == "__main__":
    unittest.main()
