#!/usr/bin/env python3
"""HTTP tests for `POST /api/chat/upload` (Phase 3 section 2) against the real dispatcher.

Guards (gate, cookie, exact octet-stream type, Origin, 411, framing), refusals before
the body is read (413, 423, 503 concurrency, 429, 507) that the client can still read,
bad queries, a slow-but-alive upload that outlives the 5 s body deadline, a stalled
one that is cut, a client that vanishes mid-body, and logs that never carry names.

Run: python3 -m pytest tests/test_chat_media_upload.py -q
"""

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402
from test_chat_media_helpers import make_jpeg_header, make_m4a, make_real_m4a  # noqa: E402

import chat_media_endpoint  # noqa: E402
import chat_upload_endpoint  # noqa: E402
import request_body_reader  # noqa: E402
import unlock_gate  # noqa: E402
from lib import chat_media_store  # noqa: E402

SECRET_NAME = "ZZNAME-private-file-5512.pdf"


class ChatMediaHttpTestBase(ChatHttpTestBase):
    """ChatHttpTestBase plus the media routes pointed at the same chat dir, session unlocked."""

    def setUp(self):
        super().setUp()
        for module in (chat_upload_endpoint, chat_media_endpoint):
            patcher = mock.patch.object(module, "CHAT_DIR", self.chat_dir)
            patcher.start()
            self.addCleanup(patcher.stop)
        slots = mock.patch.object(chat_upload_endpoint, "UPLOAD_SLOTS",
                                  threading.BoundedSemaphore(chat_upload_endpoint.MAX_CONCURRENT_UPLOADS))
        slots.start()
        self.addCleanup(slots.stop)
        chat_upload_endpoint.UPLOAD_LIMITER.reset()
        self.publish_lock_state("unlocked")

    def upload_headers(self, extra=None):
        headers = {"Content-Type": "application/octet-stream", "Origin": self.origin(), "Cookie": self.cookie}
        headers.update(extra or {})
        return headers

    def upload(self, kind, data, query="", headers=None):
        path = "/api/chat/upload?kind=%s%s" % (kind, query)
        return self.fx.request("POST", path, body=data, extra_headers=self.upload_headers(headers))

    def upload_ok(self, kind="photo", data=None, query=""):
        status, _headers, body = self.upload(kind, data if data is not None else make_jpeg_header(), query)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def raw_connection(self, path, declared_length, extra_headers=None):
        """A socket with request headers sent and no body yet."""
        sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=10)
        headers = self.upload_headers(extra_headers)
        lines = ["POST %s HTTP/1.1" % path, "Host: 127.0.0.1:%d" % self.fx.port,
                 "Content-Length: %d" % declared_length] + ["%s: %s" % item for item in headers.items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        return sock

    @staticmethod
    def read_response(sock, timeout=10):
        sock.settimeout(timeout)
        data = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            except ConnectionResetError:
                break
            if not chunk:
                break
            data += chunk
            if b"\r\n\r\n" in data:
                head, _, rest = data.partition(b"\r\n\r\n")
                length = [line for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")]
                if length and len(rest) >= int(length[0].split(b":")[1]):
                    break
        return data

    def store_entries(self):
        media_dir = self.chat_dir / "media"
        return sorted(name for name in os.listdir(media_dir) if name != ".tmp") if media_dir.exists() else []

    def temp_entries(self):
        temp_dir = self.chat_dir / "media" / ".tmp"
        return os.listdir(temp_dir) if temp_dir.exists() else []


class UploadGuardsTest(ChatMediaHttpTestBase):
    def test_gate_off_is_the_unknown_route_404(self):
        unlock_gate.GATE_ENABLED_CACHE = False
        unknown = self.fx.request("POST", "/api/nope", body=b"x", extra_headers=self.upload_headers())
        status, _, body = self.upload("photo", make_jpeg_header())
        self.assertEqual((status, body), (404, unknown[2]))

    def test_cookie_required(self):
        status, _, _ = self.fx.request("POST", "/api/chat/upload?kind=photo", body=make_jpeg_header(),
                                       extra_headers={"Content-Type": "application/octet-stream", "Origin": self.origin()})
        self.assertEqual(status, 401)

    def test_content_type_must_be_exactly_octet_stream(self):
        for content_type in ("application/json", "text/plain", "multipart/form-data; boundary=x",
                             "application/octet-stream; charset=utf-8", ""):
            status, headers, _ = self.upload("photo", make_jpeg_header(), headers={"Content-Type": content_type})
            self.assertEqual(status, 415, content_type)
            self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(self.upload("photo", make_jpeg_header(), headers={"Content-Type": "Application/Octet-Stream"})[0], 200)

    def test_origin_required_and_allowlisted(self):
        self.assertEqual(self.upload("photo", make_jpeg_header(), headers={"Origin": "https://evil.example"})[0], 403)
        headers = self.upload_headers()
        del headers["Origin"]
        status, _, _ = self.fx.request("POST", "/api/chat/upload?kind=photo", body=make_jpeg_header(), extra_headers=headers)
        self.assertEqual(status, 403)
        self.assertEqual(self.fx.request("OPTIONS", "/api/chat/upload", extra_headers=self.upload_headers())[0], 405)

    def test_content_length_required(self):
        sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
        lines = ["POST /api/chat/upload?kind=photo HTTP/1.1", "Host: 127.0.0.1:%d" % self.fx.port]
        lines += ["%s: %s" % item for item in self.upload_headers().items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.assertIn(b" 411 ", self.read_response(sock).split(b"\r\n")[0])
        sock.close()

    def test_chunked_upload_refused(self):
        status, _, _ = self.upload("photo", b"", headers={"Transfer-Encoding": "chunked"})
        self.assertEqual(status, 400)

    def test_bad_queries(self):
        for query in ("", "&kind=voice", "&name=a.pdf"):
            path = "/api/chat/upload?" + ("kind=photo" + query if query else "")
            status, _, _ = self.fx.request("POST", path, body=b"x", extra_headers=self.upload_headers())
            self.assertEqual(status, 400, query)
        for kind, query in (("script", ""), ("document", ""), ("document", "&name=x.zip"),
                            ("voice", "&duration=nan"), ("voice", "&duration=-1"), ("voice", "&duration=inf"),
                            ("voice", "&duration=abc"), ("PHOTO", "")):
            self.assertEqual(self.upload(kind, b"x", query)[0], 400, (kind, query))
        self.assertEqual(self.upload("photo", b"")[0], 400)


class UploadRefusalsBeforeBodyTest(ChatMediaHttpTestBase):
    def refused_before_body(self, kind, declared, expected_status):
        sock = self.raw_connection("/api/chat/upload?kind=%s" % kind, declared)
        response = self.read_response(sock)
        sock.close()
        self.assertIn(b" %d " % expected_status, response.split(b"\r\n")[0], response[:200])
        self.assertEqual(self.temp_entries(), [])
        return response

    def test_oversize_declared_length_is_413_before_reading(self):
        self.refused_before_body("photo", chat_media_store.UPLOAD_INPUT_CAPS["photo"] + 1, 413)
        self.refused_before_body("voice", 10 * 1024 * 1024 + 1, 413)

    def test_locked_session_is_423_before_reading(self):
        self.publish_lock_state("locked")
        response = self.refused_before_body("photo", 5000, 423)
        self.assertIn(b"session_locked", response)

    def test_unknown_lock_state_fails_closed(self):
        chat_log_dir = self.chat_dir / "events.jsonl"
        chat_log_dir.unlink()
        import chat_log_head
        chat_log_head.HEADS.clear()
        self.assertEqual(self.upload("photo", make_jpeg_header())[0], 423)

    def test_third_concurrent_upload_is_503(self):
        self.assertTrue(chat_upload_endpoint.UPLOAD_SLOTS.acquire(blocking=False))
        self.assertTrue(chat_upload_endpoint.UPLOAD_SLOTS.acquire(blocking=False))
        try:
            status, headers, _ = self.upload("photo", make_jpeg_header())
            self.assertEqual((status, headers.get("Retry-After")), (503, "2"))
        finally:
            chat_upload_endpoint.UPLOAD_SLOTS.release()
            chat_upload_endpoint.UPLOAD_SLOTS.release()
        self.assertEqual(self.upload("photo", make_jpeg_header())[0], 200)

    def test_rate_limit_is_429(self):
        with mock.patch.object(chat_upload_endpoint, "UPLOAD_LIMITER",
                               chat_upload_endpoint.SlidingWindowRateLimiter(max_events=2, window_seconds=600)):
            self.upload_ok()
            self.upload_ok()
            status, headers, _ = self.upload("photo", make_jpeg_header())
        self.assertEqual(status, 429)
        self.assertTrue(int(headers["Retry-After"]) >= 1)

    def test_low_disk_is_507(self):
        with mock.patch.object(chat_media_store, "free_bytes_on", return_value=1024):
            self.assertEqual(self.upload("photo", make_jpeg_header())[0], 507)
        with mock.patch.object(chat_media_store, "free_bytes_on", side_effect=OSError()):
            self.assertEqual(self.upload("photo", make_jpeg_header())[0], 507)
        self.assertEqual(self.store_entries(), [])


class UploadStoreTest(ChatMediaHttpTestBase):
    def test_photo_upload_returns_public_fields(self):
        payload = self.upload_ok("photo", make_jpeg_header(200, 100))
        self.assertEqual(set(payload), {"ok", "media_id", "kind", "mime", "size", "width", "height", "duration_s", "name"})
        self.assertEqual((payload["kind"], payload["mime"], payload["width"], payload["height"]), ("photo", "image/jpeg", 200, 100))
        sidecar = chat_media_store.read_sidecar(self.chat_dir, payload["media_id"])
        self.assertEqual((sidecar["state"], sidecar["origin"]), ("pending", "upload"))
        self.assertEqual(self.get("/api/chat/media/" + payload["media_id"])[0], 404)   # pending is never served
        self.assertEqual(self.temp_entries(), [])

    def test_voice_and_document_uploads(self):
        voice = self.upload_ok("voice", make_real_m4a(3.0), "&duration=2.9")
        self.assertEqual((voice["mime"], voice["name"]), ("audio/mp4", None))
        self.assertAlmostEqual(voice["duration_s"], 3.0, delta=0.2)
        document = self.upload_ok("document", b"%PDF-1.5 x", "&name=" + SECRET_NAME)
        self.assertEqual(document["name"], SECRET_NAME)
        joined = "\n".join(self.log_lines)
        self.assertNotIn("ZZNAME", joined)
        self.assertNotIn(document["media_id"], joined)
        self.assertIn(document["media_id"][:6], joined)

    def test_unsupported_content_is_400_with_reason(self):
        status, _, body = self.upload("photo", b"<html><script>x</script></html>")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "unsupported", "reason": "not_an_image"})
        status, _, body = self.upload("voice", make_m4a(3.0, with_video=True))
        self.assertEqual(json.loads(body)["reason"], "voice_has_video")
        self.assertEqual(self.store_entries(), [])

    def test_slow_but_alive_upload_outlives_the_body_deadline(self):
        data = make_jpeg_header() + b"\x00" * 3000
        sock = self.raw_connection("/api/chat/upload?kind=photo", len(data))
        pieces = [data[index:index + 500] for index in range(0, len(data), 500)]
        for piece in pieces:   # ~7 s in total, past BODY_DEADLINE_SECONDS (5)
            sock.sendall(piece)
            time.sleep(1.0)
        response = self.read_response(sock)
        sock.close()
        self.assertIn(b" 200 ", response.split(b"\r\n")[0])

    def test_stalled_upload_is_cut_and_cleaned(self):
        with mock.patch.object(request_body_reader, "STREAM_PER_READ_TIMEOUT_SECONDS", 0.5):
            sock = self.raw_connection("/api/chat/upload?kind=photo", 10000)
            sock.sendall(make_jpeg_header())
            response = self.read_response(sock, timeout=5)
            sock.close()
        self.assertEqual(response, b"")   # no response: the client is presumed gone
        time.sleep(0.2)
        self.assertEqual((self.temp_entries(), self.store_entries()), ([], []))
        self.upload_ok()   # the slot was released

    def test_overall_deadline_cuts_a_trickle(self):
        with mock.patch.object(request_body_reader, "STREAM_OVERALL_DEADLINE_SECONDS", 1.0):
            sock = self.raw_connection("/api/chat/upload?kind=photo", 10000)
            for _ in range(6):
                try:
                    sock.sendall(b"\xff")
                except OSError:
                    break
                time.sleep(0.4)
            response = self.read_response(sock, timeout=3)
            sock.close()
        self.assertNotIn(b" 200 ", response)
        time.sleep(0.3)
        self.assertEqual(self.temp_entries(), [])

    def test_client_vanishing_mid_body_leaves_nothing(self):
        sock = self.raw_connection("/api/chat/upload?kind=photo", 100000)
        sock.sendall(make_jpeg_header() + b"\x00" * 1000)
        sock.close()
        deadline = time.time() + 5
        while time.time() < deadline and self.temp_entries():
            time.sleep(0.05)
        self.assertEqual((self.temp_entries(), self.store_entries()), ([], []))
        self.upload_ok()
