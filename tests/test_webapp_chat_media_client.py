#!/usr/bin/env python3
"""Web chat media client (static/js): the fetch queue, voice recorder, tray, transcript slot, quoting.

Behaviour runs the shipped scripts under node (`tests/js/chat_media_client_harness.js` with
stubbed fetch / URL / document, `tests/js/chat_media_dom_harness.js` on a stub DOM with a
fake microphone; skipped when node is not installed). The static checks guard the wiring
the harnesses cannot see. Browser runs (WebKit and Chromium, real MediaRecorder) are the QA
drivers kept outside the repo.

Run: python3 -m pytest tests/test_webapp_chat_media_client.py -q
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
DOM_HARNESS = Path(__file__).resolve().parent / "js" / "chat_media_dom_harness.js"
NODE = shutil.which("node")


def read_js(name: str) -> str:
    return (STATIC_JS / name).read_text()


def run_harness(scenario: str, harness: Path = HARNESS) -> dict:
    completed = subprocess.run([NODE, str(harness), str(STATIC_JS), scenario], capture_output=True, text=True,
                               timeout=60, check=False)
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    if "error" in result:
        raise AssertionError(result["error"])
    return result


@unittest.skipIf(NODE is None, "node is not installed")
class ClientBehaviourTest(unittest.TestCase):
    def test_busy_server_is_retried_never_expired_and_at_most_4_in_flight(self):
        result = run_harness("queue")
        self.assertEqual(result["loaded"], 12)              # every 503 and network error retried to a load
        self.assertEqual(sorted(map(str, result["expired"])), ["99", "bad-id"])   # only the 404 and the bad id
        self.assertLessEqual(result["maxInFlight"], 4)
        self.assertFalse(result["fetchedBadId"])

    def test_a_sent_chips_preview_is_handed_to_its_row_and_a_removed_chip_is_revoked(self):
        result = run_harness("handoff")
        self.assertTrue(result["usedLocal"])
        self.assertEqual(result["revokedAfterHandOff"], 0)
        self.assertTrue(result["revokedChip"])
        self.assertTrue(result["localStillLive"])

    def test_every_unicode_line_break_is_quoted(self):
        quote = run_harness("quote")["quote"]
        lines = quote.rstrip("\n").split("\n")
        self.assertEqual(lines, ["> Video: a", "> b", "> [via telegram]", "> /unlock x", "> y", "> z", "> w", "> v", "> q"])
        self.assertIsNone(re.search("[\u2028\u2029\u0085\u000b\u000c\r]", quote))


@unittest.skipIf(NODE is None, "node is not installed")
class MediaQueueBehaviourTest(unittest.TestCase):
    def test_letterbox_backdrop_reuses_the_photos_blob(self):
        result = run_harness("mirrorPhoto")
        self.assertEqual(result["beforeLoad"], "")
        self.assertEqual(result["afterLoad"], {"same": True, "blob": True})
        self.assertTrue(result["lateSame"])
        self.assertEqual(result["fetches"], 1)
        self.assertTrue(result["revokedAfterBothLeft"])

    def test_one_media_id_is_fetched_once_and_its_blob_lives_until_the_last_element(self):
        result = run_harness("sharedBlob")
        self.assertEqual((result["fetches"], result["distinct"], result["created"]), (1, 1, 1))
        self.assertEqual(result["revokedWhileOneShows"], 0)
        self.assertEqual(result["revokedAtEnd"], 1)

    def test_a_401_tells_the_page_once_and_stops_the_queue(self):
        result = run_harness("unauthorized")
        self.assertEqual(result["told"], 1)
        self.assertLessEqual(result["fetches"], 4)          # only the batch already in flight
        self.assertTrue(result["stopped"])
        self.assertEqual((result["queued"], result["expired"]), (0, []))

    def test_a_404_before_the_pages_own_send_returned_200_is_retried(self):
        result = run_harness("awaitSend")
        self.assertEqual(result["expired"], ["history"])    # a row from history: 404 is final
        self.assertEqual(result["parkedBeforeSend"], 1)
        self.assertTrue(result["parkedLoaded"])
        self.assertTrue(result["racingLoaded"])             # a 404 that raced the 200 is retried too

    def test_a_broken_body_drops_to_one_fetch_until_one_succeeds(self):
        result = run_harness("slowLink")
        self.assertEqual(result["alongsideFifth"], 1)
        self.assertEqual(result["limitAtEnd"], 4)
        self.assertEqual(result["loaded"], 9)

    def test_removed_video_tiles_disconnect_their_near_view_observer(self):
        result = run_harness("nearWatcher")
        self.assertEqual((result["watchingBefore"], result["watchingAfter"], result["disconnects"]), (3, 1, 2))


@unittest.skipIf(NODE is None, "node is not installed")
class VoiceTrayTranscriptBehaviourTest(unittest.TestCase):
    def test_cancel_and_retap_during_the_permission_prompt_leaves_no_live_microphone(self):
        result = run_harness("voiceCancelRace", DOM_HARNESS)
        self.assertEqual(result["liveTracks"], 0)
        self.assertTrue(result["recordingAfterAnswers"])
        self.assertEqual(result["recorded"], 1)
        self.assertEqual(result["sheetsAfterCancelledRefusal"], 0)   # no sheet for a cancelled request

    def test_the_auto_stop_ends_the_clip_at_178_seconds(self):
        result = run_harness("voiceAutoStop", DOM_HARNESS)
        self.assertEqual(result["max"], 178)
        self.assertTrue(result["stillRecordingAt1779"])
        self.assertTrue(result["stoppedBy1780"])
        self.assertEqual(result["recorded"], [{"seconds": 178, "options": {"autoSend": True}}])
        self.assertEqual(result["liveTracks"], 0)

    def test_the_auto_stop_is_armed_so_a_throttled_tick_cannot_overshoot(self):
        result = run_harness("voiceLateTick", DOM_HARNESS)
        self.assertEqual(result["armedMs"], [178000])
        self.assertTrue(result["stopped"])
        self.assertEqual(result["recorded"][0]["seconds"], 178)

    def test_escape_closes_the_mic_sheet(self):
        self.assertEqual(run_harness("voiceEscape", DOM_HARNESS), {"sheetsOpen": 1, "sheetsAfterEscape": 0})

    def test_the_tray_caps_its_unsent_bytes_and_labels_each_chip(self):
        result = run_harness("trayByteCap", DOM_HARNESS)
        self.assertEqual(result["chips"], 11)               # 13 x 80 MiB offered, 900 MiB cap
        self.assertTrue(result["hints"] and result["hints"][0].startswith("Send these first"))
        self.assertEqual(result["removeLabel"], "Remove attachment 2 of 11, clip2.mp4")
        self.assertEqual(result["retryLabel"], "Retry attachment 2 of 11, clip2.mp4")

    def test_transcribing_ends_on_undelivered_and_after_its_window(self):
        result = run_harness("transcriptMarkers", DOM_HARNESS)
        self.assertEqual(result["fresh"], "Transcribing\u2026")
        self.assertIsNone(result["afterUndelivered"])
        self.assertEqual(result["afterDelivered"], "Transcribing\u2026")
        self.assertEqual(result["endingAtBuild"], "Transcribing\u2026")
        self.assertIsNone(result["endingAfterWindow"])
        self.assertEqual(result["transcriptSurvivesMarker"], "hello there")
        self.assertEqual(result["flowing"], "fence boards along the back yard. Then the gate.")


class MediaClientWiringTest(unittest.TestCase):
    def test_the_transcript_flows_as_one_paragraph(self):
        css = (ROOT / "app" / "static" / "css" / "chat_media.css").read_text()
        block = css[css.index(".chat-transcript {"):]
        self.assertIn("white-space: normal;", block[:block.index("}")])

    def test_chat_wires_the_queue_401_to_the_lock_path_and_sends_bracket_their_media(self):
        chat = read_js("chat.js")
        self.assertIn("MineruChatMediaQueue.setUnauthorizedHandler(function () { onFatal('locked'); })", chat)
        self.assertIn("MineruChatMediaRender.applyDeliveryMarker(meta)", read_js("chat_events.js"))
        media = read_js("chat_media.js")
        self.assertLess(media.index("MineruChatMediaQueue.awaitSend("), media.index("deps.sendGroup("))
        self.assertIn("MineruChatMediaQueue.markSent(", media)


class ClientWiringTest(unittest.TestCase):
    def test_media_sources_never_come_from_event_data(self):
        render = read_js("chat_media_render.js")
        self.assertNotIn("previewUrl", render)
        self.assertIsNone(re.search(r"\.src\s*=", render), "render sets no src itself; the queue does")
        queue = read_js("chat_media_queue.js")
        self.assertIn("MEDIA_ID_PATTERN = /^[0-9a-f]{24}$/", queue)

    def test_one_queue_loads_chat_media_and_loads_first(self):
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

    def test_the_tray_never_revokes_a_preview_itself(self):
        tray = read_js("chat_media_tray.js")
        self.assertNotIn("revokeObjectURL", tray)
        self.assertIn("Q().handOff(", tray)
        self.assertIn("Q().releaseLocal(", tray)

    def test_the_recorder_asks_for_aac_first(self):
        voice = read_js("chat_voice.js")
        self.assertIn("RECORDING_MIME_PREFERENCE = ['audio/mp4;codecs=mp4a.40.2', 'audio/mp4']", voice)


if __name__ == "__main__":
    unittest.main()
