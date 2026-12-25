#!/usr/bin/env python3
"""Adversarial tests for the web chat media surface (Phase 3 sections 1, 2, 6, 7) not covered elsewhere.

- Foreign-owned sidecars, content and media dirs are refused (simulated with a patched uid).
- Polyglot and mismatched-kind uploads: a JPEG that also carries HTML is served only as
  `image/jpeg` with nosniff and a sandbox CSP; bytes of one kind declared as another are 400.
- Path tricks in the document `name` never reach the store's file names.
- The media GET: repeated `Range` headers are 416, one-byte and last-byte ranges, HEAD with a range.
- The streamed upload path: a disk-write failure answers 500 and leaves no temp file; a handler
  crash mid-body answers 500 and closes the connection (no body tail parsed as a request).
- Background services (push, retention, idempotency seed) start only with the gate on.

Run: python3 -m pytest tests/test_chat_media_adversarial.py -q
"""

import errno
import json
import os
import socket
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_media_upload import ChatMediaHttpTestBase  # noqa: E402
from test_chat_media_helpers import make_jpeg_header, make_m4a, make_mp4, make_png  # noqa: E402

import chat_upload_endpoint  # noqa: E402
import request_body_reader  # noqa: E402
import server  # noqa: E402
from lib import chat_media_sidecar, chat_media_store, chat_media_sweep  # noqa: E402


class ForeignOwnerTest(ChatMediaHttpTestBase):
    """Every read refuses a file another user owns (the uid check, simulated by changing ours)."""

    def test_foreign_sidecar_content_and_dir_are_refused(self):
        media_id = self.upload_ok("photo")["media_id"]
        sidecar = chat_media_store.read_sidecar(self.chat_dir, media_id)
        self.assertIsNotNone(sidecar)
        other_uid = os.getuid() + 1
        with mock.patch.object(chat_media_sidecar.os, "getuid", return_value=other_uid):
            self.assertIsNone(chat_media_store.read_sidecar(self.chat_dir, media_id))
            with self.assertRaises(PermissionError):
                chat_media_store.open_content(self.chat_dir, sidecar)
            with self.assertRaises(PermissionError):
                chat_media_store.ensure_media_dir(self.chat_dir)
        with mock.patch.object(chat_media_sweep.os, "getuid", return_value=other_uid):
            counts = chat_media_store.sweep_media(self.chat_dir, time.time() + 10 * 24 * 3600)
        self.assertEqual(sum(counts.values()), 0)   # a store we do not own is never swept
        self.assertIsNotNone(chat_media_store.read_sidecar(self.chat_dir, media_id))


class PolyglotAndMismatchTest(ChatMediaHttpTestBase):
    def test_jpeg_html_polyglot_is_served_only_as_an_inert_image(self):
        polyglot = make_jpeg_header() + b"<html><script>alert(document.cookie)</script></html>"
        media_id = self.upload_ok("photo", polyglot)["media_id"]
        self.assertEqual(self.post("/api/chat/send", {"client_msg_id": "poly_0001", "text": "",
                                                      "attachments": [media_id]})[0], 200)
        status, headers, body = self.get("/api/chat/media/" + media_id)
        self.assertEqual((status, body), (200, polyglot))
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertEqual(headers["Content-Disposition"], "inline")

    def test_bytes_of_one_kind_declared_as_another_are_refused(self):
        cases = (
            ("voice", make_png(), "", "not_mp4_audio"),
            ("voice", make_mp4(2.0), "", "voice_has_video"),
            ("photo", make_m4a(2.0), "", "not_an_image"),
            ("photo", b"%PDF-1.7 hello", "", "not_an_image"),
            ("video", make_png(), "", "not_a_video"),
            ("video", make_mp4(2.0, major=b"heic"), "", "not_a_video"),
            ("video", make_mp4(2.0, major=b"mif1"), "", "not_a_video"),
            ("document", make_jpeg_header(), "&name=scan.pdf", "not_pdf"),
            ("document", make_jpeg_header(), "&name=notes.txt", "nul_byte"),
            ("document", b"\xff\xd8\xff\xe0 caf\xe9", "&name=notes.md", "not_utf8"),
            ("document", b"%PDF-1.4\x00 binary", "&name=x.json", "nul_byte"),
        )
        for kind, data, query, reason in cases:
            status, _, body = self.upload(kind, data, query)
            self.assertEqual((status, json.loads(body)), (400, {"error": "unsupported", "reason": reason}), kind)
        self.assertEqual(self.store_entries(), [])
        self.assertEqual(self.temp_entries(), [])


class DocumentNamePathTricksTest(ChatMediaHttpTestBase):
    def test_name_never_shapes_a_file_name(self):
        tricks = {
            "..%2F..%2Fetc%2Fpasswd.txt": "etcpasswd.txt",
            "%2Fabs%2Fpath.md": "abspath.md",
            "a%00b.txt": "ab.txt",
            "x.txt%2F": "x.txt",
            "C%3A%5Cwin%5Cfile.csv": "Cwinfile.csv",
            "%E2%80%AEtxt.exe.log": "txt.exe.log",
        }
        for raw, expected in tricks.items():
            document = self.upload_ok("document", b"ok", "&name=" + raw)
            self.assertEqual(document["name"], expected, raw)
        for entry in self.store_entries():
            self.assertRegex(entry, r"^[0-9a-f]{24}(\.meta\.json|\.(txt|md|csv|log))$")

    def test_bad_names_are_400_before_any_write(self):
        for raw in ("evil.exe", "noext", ".txt", "%2E%2E", "a.txt&name=b.txt", "x" * 1100 + ".txt"):
            status, _, _ = self.upload("document", b"ok", "&name=" + raw)
            self.assertEqual(status, 400, raw[:40])
        self.assertEqual(self.upload("document", b"ok")[0], 400)   # no name at all
        self.assertEqual(self.store_entries(), [])


class MediaRangeEdgeTest(ChatMediaHttpTestBase):
    def sent_photo(self):
        data = make_jpeg_header() + bytes(range(256)) * 4
        media_id = self.upload_ok("photo", data)["media_id"]
        self.assertEqual(self.post("/api/chat/send", {"client_msg_id": "r_" + media_id[:10], "text": "",
                                                      "attachments": [media_id]})[0], 200)
        return media_id, data

    def raw_get(self, path, header_lines, method="GET"):
        sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=10)
        lines = ["%s %s HTTP/1.1" % (method, path), "Host: 127.0.0.1:%d" % self.fx.port,
                 "Cookie: %s" % self.cookie] + header_lines
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        data = self.read_response(sock)
        sock.close()
        return data

    def test_repeated_range_headers_are_416(self):
        media_id, data = self.sent_photo()
        response = self.raw_get("/api/chat/media/" + media_id, ["Range: bytes=0-1", "Range: bytes=2-3"])
        self.assertIn(b" 416 ", response.split(b"\r\n")[0])
        self.assertIn(("Content-Range: bytes */%d" % len(data)).encode(), response)

    def test_one_byte_and_last_byte_ranges(self):
        media_id, data = self.sent_photo()
        size = len(data)
        for header, expected in (("bytes=0-0", data[:1]), ("bytes=%d-" % (size - 1), data[-1:]),
                                 ("bytes=-1", data[-1:]), ("bytes=%d-%d" % (size - 1, size + 50), data[-1:])):
            status, headers, body = self.get("/api/chat/media/" + media_id, headers={"Range": header})
            self.assertEqual((status, body), (206, expected), header)
            self.assertEqual(headers["Content-Length"], "1")
            self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_head_with_a_range_sends_headers_only(self):
        media_id, _data = self.sent_photo()
        response = self.raw_get("/api/chat/media/" + media_id, ["Range: bytes=0-9"], method="HEAD")
        head, _, rest = response.partition(b"\r\n\r\n")
        self.assertIn(b" 206 ", head.split(b"\r\n")[0])
        self.assertIn(b"Content-Length: 10", head)
        self.assertEqual(rest, b"")


class StreamedUploadFaultsTest(ChatMediaHttpTestBase):
    def test_disk_write_failure_is_500_and_leaves_no_temp(self):
        real_os = request_body_reader.os

        class FullDiskOs:
            def __getattr__(self, name):
                return getattr(real_os, name)

            @staticmethod
            def write(fd, data):
                raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(request_body_reader, "os", FullDiskOs()):
            status, _, body = self.upload("photo", make_jpeg_header() + b"\x00" * 200000)
        self.assertEqual(status, 500, body)
        self.assertEqual((self.temp_entries(), self.store_entries()), ([], []))
        self.assertTrue(any("StreamWriteFailed" in line for line in self.log_lines))
        self.upload_ok()   # the slot was released

    def test_handler_crash_mid_body_closes_the_connection(self):
        def crash_after_a_partial_read(body, *_args):
            body.handler.rfile.read1(10)
            body.received = 10
            raise RuntimeError("boom")

        payload = make_jpeg_header() + b"\x00" * 5000
        smuggled = b"GET /api/nope HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % self.fx.port
        with mock.patch.object(chat_upload_endpoint, "receive_and_finalize", side_effect=crash_after_a_partial_read):
            sock = self.raw_connection("/api/chat/upload?kind=photo", len(payload))
            sock.sendall(payload + smuggled)
            response = self.read_response(sock)
            time.sleep(0.3)
            sock.settimeout(2)
            try:
                tail = sock.recv(65536)
            except (socket.timeout, ConnectionResetError):
                tail = b""
            sock.close()
        self.assertIn(b" 500 ", response.split(b"\r\n")[0])
        self.assertEqual((response + tail).count(b"HTTP/1."), 1)   # the trailing bytes never became a request
        self.assertTrue(any("handler crashed" in line for line in self.log_lines))


class GateOnlyServicesTest(ChatMediaHttpTestBase):
    def test_background_services_start_only_with_the_gate_on(self):
        with mock.patch.object(server.chat_endpoints, "seed_idempotency_ledger") as seed, \
                mock.patch.object(server.chat_push_notifier, "start_chat_push_notifier") as push, \
                mock.patch.object(server.chat_media_retention, "start_media_retention") as retention:
            self.assertFalse(server.start_gate_only_services(False))
            self.assertEqual((seed.call_count, push.call_count, retention.call_count), (0, 0, 0))
            self.assertTrue(server.start_gate_only_services(True))
            self.assertEqual((seed.call_count, push.call_count, retention.call_count), (1, 1, 1))


class OutboundHeifTest(ChatMediaHttpTestBase):
    def test_outbound_heif_still_is_not_stored_as_a_video(self):
        source = self.chat_dir.parent / "still.heic"
        source.write_bytes(make_mp4(2.0, major=b"heic"))
        with self.assertRaises(chat_media_store.MediaRejected):
            chat_media_store.store_outbound_media(self.chat_dir, source, "caption")
        self.assertEqual(self.store_entries(), [])
