#!/usr/bin/env python3
"""Upload rules and media-stream bounds against the real dispatcher (gate on, valid cookie, unlocked).

Covers the pixel-size gate, the voice cap and duration hint, the pending ceiling, access-line
redaction of upload names, the trickle floor, and the cap and deadline on media streams.

Run: python3 -m pytest tests/test_chat_media_upload_rules_http.py -q
"""

import json
import socket
import sys
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_media_upload import ChatMediaHttpTestBase  # noqa: E402
from test_chat_media_helpers import box, make_jpeg_header, make_mp4, make_real_m4a  # noqa: E402
from test_chat_media_store_hardening import png_header_only  # noqa: E402

import chat_media_endpoint  # noqa: E402
import request_body_reader  # noqa: E402
import server as server_module  # noqa: E402
from lib import chat_media_store  # noqa: E402


def slot_count(semaphore) -> int:
    return semaphore._value


class MediaUploadRulesTest(ChatMediaHttpTestBase):
    def unsupported_reason(self, kind, data, query=""):
        status, _, body = self.upload(kind, data, query)
        self.assertEqual(status, 400, body)
        payload = json.loads(body)
        self.assertEqual(payload["error"], "unsupported")
        return payload["reason"]

    def test_pixel_bomb_is_400_too_large(self):
        self.assertEqual(self.unsupported_reason("photo", png_header_only(20000, 20000)), "too_large")
        self.assertEqual(self.store_entries(), [])

    def test_voice_over_180_seconds_is_400_too_long(self):
        self.assertEqual(self.unsupported_reason("voice", make_real_m4a(182.0), "&duration=5"), "too_long")

    def test_duration_hint_is_ascii_decimal_and_not_zero(self):
        for hint in ("1e-320", "1e2", "1_0", "%D9%A3", "0.0001", "0", "+5", "5.", ".5", "nan", "inf"):
            status, _, _ = self.upload("voice", make_real_m4a(2.0), "&duration=" + hint)
            self.assertEqual(status, 400, hint)
        self.assertEqual(self.upload_ok("voice", make_real_m4a(2.0), "&duration=2.5")["kind"], "voice")

    def test_upload_refused_507_past_the_pending_ceiling(self):
        one = len(make_jpeg_header())
        with mock.patch.object(chat_media_store, "PENDING_BUDGET_BYTES", one + one // 2):
            self.upload_ok()
            status, _, body = self.upload("photo", make_jpeg_header())
        self.assertEqual(status, 507, body)
        self.assertEqual(len([name for name in self.store_entries() if name.endswith(".meta.json")]), 1)

    def test_absolute_form_target_is_redacted_in_the_access_line(self):
        sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=10)
        target = "http://127.0.0.1:%d/api/chat/upload?kind=document&name=CANARYABS.txt" % self.fx.port
        lines = ["POST %s HTTP/1.1" % target, "Host: 127.0.0.1:%d" % self.fx.port, "Content-Length: 5"]
        lines += ["%s: %s" % item for item in self.upload_headers().items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\nhello").encode("latin-1"))
        response = self.read_response(sock)
        sock.close()
        self.assertIn(b" 200 ", response.split(b"\r\n")[0])
        time.sleep(0.1)
        self.assertNotIn("CANARYABS", "\n".join(self.log_lines))
        self.assertEqual(server_module.redact_request_line("POST %s HTTP/1.1" % target),
                         "POST /api/chat/upload?... HTTP/1.1")

    def test_trickling_upload_is_cut_by_the_progress_floor(self):
        with mock.patch.object(request_body_reader, "STREAM_PROGRESS_WINDOW_SECONDS", 1.0), \
                mock.patch.object(request_body_reader, "STREAM_PROGRESS_MIN_BYTES", 1000):
            sock = self.raw_connection("/api/chat/upload?kind=photo", 100000)
            started = time.monotonic()
            for _ in range(12):
                try:
                    sock.sendall(b"\xff")
                except OSError:
                    break
                time.sleep(0.25)
            response = self.read_response(sock, timeout=3)
            sock.close()
        self.assertNotIn(b" 200 ", response)
        self.assertLess(time.monotonic() - started, 8.0)
        time.sleep(0.3)
        self.assertEqual(self.temp_entries(), [])
        self.upload_ok()   # the upload slot came back

    def test_steady_slow_upload_above_the_floor_completes(self):
        data = make_jpeg_header() + b"\x00" * 6000
        with mock.patch.object(request_body_reader, "STREAM_PROGRESS_WINDOW_SECONDS", 1.0), \
                mock.patch.object(request_body_reader, "STREAM_PROGRESS_MIN_BYTES", 1000):
            sock = self.raw_connection("/api/chat/upload?kind=photo", len(data))
            for index in range(0, len(data), 800):   # 3200 B/s, over the patched 1000 B/s floor
                sock.sendall(data[index:index + 800])
                time.sleep(0.25)
            response = self.read_response(sock)
            sock.close()
        self.assertIn(b" 200 ", response.split(b"\r\n")[0])


class MediaStreamBoundsTest(ChatMediaHttpTestBase):
    def setUp(self):
        super().setUp()
        self.slots = threading.BoundedSemaphore(2)
        patcher = mock.patch.object(chat_media_endpoint, "MEDIA_STREAM_SLOTS", self.slots)
        patcher.start()
        self.addCleanup(patcher.stop)

    def outbound_video(self, padding_bytes: int) -> str:
        source = self.chat_dir.parent / "clip.mp4"
        source.write_bytes(make_mp4(2.0) + box(b"free", b"\x00" * padding_bytes))
        return chat_media_store.store_outbound_media(self.chat_dir, source, None)["meta"]["media_id"]

    def slow_reader(self, media_id: str) -> socket.socket:
        """A GET that never reads its body (tiny receive buffer), like a deliberately slow reader."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect(("127.0.0.1", self.fx.port))
        sock.sendall(("GET /api/chat/media/%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s\r\n\r\n"
                      % (media_id, self.fx.port, self.cookie)).encode("latin-1"))
        return sock

    def wait_for_slots(self, expected: int, seconds: float) -> bool:
        give_up = time.monotonic() + seconds
        while time.monotonic() < give_up:
            if slot_count(self.slots) == expected:
                return True
            time.sleep(0.05)
        return False

    def test_media_streams_are_capped_with_503_retry_after(self):
        media_id = self.outbound_video(1024)
        self.assertTrue(self.slots.acquire(blocking=False) and self.slots.acquire(blocking=False))
        status, headers, _ = self.get("/api/chat/media/" + media_id)
        self.assertEqual((status, headers.get("Retry-After")), (503, "1"))
        self.slots.release()
        self.slots.release()
        for range_header, expected in ((None, 200), ("bytes=0-9", 206), ("bytes=999999999-", 416)):
            extra = {"Range": range_header} if range_header else None
            self.assertEqual(self.get("/api/chat/media/" + media_id, headers=extra)[0], expected)
        self.assertTrue(self.wait_for_slots(2, 2.0))   # every outcome gave its slot back

    def test_slow_readers_are_cut_and_never_lock_out_unlock_or_events(self):
        media_id = self.outbound_video(16 * 1024 * 1024)
        with mock.patch.object(chat_media_endpoint, "MEDIA_BASE_DEADLINE_SECONDS", 1.5), \
                mock.patch.object(chat_media_endpoint, "MEDIA_MIN_BYTES_PER_SECOND", 10 ** 12):
            readers = [self.slow_reader(media_id) for _ in range(2)]
            self.assertTrue(self.wait_for_slots(0, 2.0))
            self.assertEqual(self.get("/api/chat/media/" + media_id)[0], 503)
            self.assertEqual(self.get("/api/chat/events")[0], 200)
            unlock_status = self.fx.request("POST", "/api/unlock", body=b'{"passphrase":"x"}',
                                            extra_headers={"Content-Type": "application/json", "Origin": self.origin()})[0]
            self.assertNotEqual(unlock_status, 503)
            self.assertTrue(self.wait_for_slots(2, 6.0))   # cut at the deadline, slots back
            for reader in readers:
                reader.close()
        self.assertEqual(self.get("/api/chat/media/" + media_id, headers={"Range": "bytes=0-9"})[0], 206)


def test_redaction_covers_absolute_and_percent_encoded_targets():
    redact = server_module.redact_request_line
    assert redact("POST http://h:1/api/chat/upload?name=A.txt HTTP/1.1") == "POST /api/chat/upload?... HTTP/1.1"
    assert redact("POST /api/chat/%75pload?name=A.txt HTTP/1.1") == "POST /api/chat/%75pload?... HTTP/1.1"
    assert redact("POST /api/chat/upload?name=A.txt HTTP/1.1") == "POST /api/chat/upload?... HTTP/1.1"
    assert redact("GET /api/chat/events?after=5 HTTP/1.1") == "GET /api/chat/events?after=5 HTTP/1.1"
