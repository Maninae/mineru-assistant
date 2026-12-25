#!/usr/bin/env python3
"""HTTP tests for send with attachments (Phase 3 section 3) and `GET/HEAD /api/chat/media/<id>` (section 6).

Send: user_msg meta.attachments, sidecars flipped to sent, the `media` spool kind, idempotent
retries (in process, after a failed spool, after a restart), every bad_attachments rule
(reuse across messages, mixed kinds, two voices, 11 ids, unknown / regex-bypass ids), and
the lock rule checked before any sidecar. Read: headers, HEAD, single ranges, 416s,
documents and pending uploads never served, id regex, symlinked content, Sec-Fetch-Site.

Run: python3 -m pytest tests/test_chat_media_send.py -q
"""

import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_media_upload import ChatMediaHttpTestBase  # noqa: E402
from test_chat_media_helpers import make_jpeg_header, make_mp4, make_png, make_real_m4a  # noqa: E402

import chat_endpoints  # noqa: E402
import chat_spool  # noqa: E402
from lib import chat_media_store  # noqa: E402


class SendAttachmentsTest(ChatMediaHttpTestBase):
    def send_media(self, client_msg_id, media_ids, text=""):
        return self.post("/api/chat/send", {"client_msg_id": client_msg_id, "text": text, "attachments": media_ids})

    def spool_records(self):
        return [json.loads(path.read_text()) for path in self.spool_files()]

    def test_album_send_logs_marks_and_spools(self):
        photos = [self.upload_ok("photo", make_jpeg_header(10 + index, 20)) for index in range(3)]
        ids = [photo["media_id"] for photo in photos]
        status, _, body = self.send_media("album_0001", ids, "caption here")
        self.assertEqual(status, 200, body)
        user_msg = self.user_msg_events()[-1]
        self.assertEqual(user_msg["body"], "caption here")
        attachments = user_msg["meta"]["attachments"]
        self.assertEqual([item["media_id"] for item in attachments], ids)
        self.assertEqual(set(attachments[0]), {"media_id", "kind", "mime", "size", "duration_s", "width", "height", "name"})
        for media_id in ids:
            sidecar = chat_media_store.read_sidecar(self.chat_dir, media_id)
            self.assertEqual((sidecar["state"], sidecar["client_msg_id"]), ("sent", "album_0001"))
        [record] = self.spool_records()
        self.assertEqual((record["kind"], record["text"], record["user_msg_seq"]), ("media", "caption here", user_msg["seq"]))
        self.assertEqual(record["attachments"][0], {"media_id": ids[0], "kind": "photo", "mime": "image/jpeg",
                                                    "ext": ".jpg", "size": photos[0]["size"], "duration_s": None})
        status, _, body = self.send_media("album_0001", ids, "caption here")
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, True))
        self.assertEqual(len(self.spool_records()), 1)

    def test_voice_send_with_empty_text(self):
        voice = self.upload_ok("voice", make_real_m4a(2.0))
        self.assertEqual(self.send_media("voice_0001", [voice["media_id"]])[0], 200)
        [record] = self.spool_records()
        self.assertEqual(record["attachments"][0]["ext"], ".m4a")
        self.assertAlmostEqual(record["attachments"][0]["duration_s"], 2.0, delta=0.2)
        self.assertEqual(self.send("text_00001", text="")[0], 400)   # no attachments: Phase 2 rule unchanged

    def test_bad_attachments(self):
        photo = self.upload_ok("photo")["media_id"]
        second = self.upload_ok("photo")["media_id"]
        voice = self.upload_ok("voice", make_real_m4a(2.0))["media_id"]
        voice_two = self.upload_ok("voice", make_real_m4a(2.0))["media_id"]
        document = self.upload_ok("document", b"hello", "&name=a.txt")["media_id"]
        cases = [
            [photo, voice], [voice, voice_two], [document, document], [photo, photo],
            [photo + "\n"], [photo.upper()], ["f" * 24], [photo] * 11, "notalist", [7], [None],
        ]
        for index, attachments in enumerate(cases):
            status, _, body = self.post("/api/chat/send", {"client_msg_id": "bad_%05d" % index, "text": "",
                                                           "attachments": attachments})
            self.assertEqual(status, 400, (attachments, body))
        self.assertEqual(self.user_msg_events(), [])
        self.assertEqual(self.send_media("ok_000001", [photo, second])[0], 200)
        status, _, body = self.send_media("ok_000002", [photo])
        self.assertEqual((status, json.loads(body)["error"]), (400, "bad_attachments"))   # reused across messages
        outbound_source = self.chat_dir.parent / "shot.png"
        outbound_source.write_bytes(make_png())
        outbound_id = chat_media_store.store_outbound_media(self.chat_dir, outbound_source, None)["meta"]["media_id"]
        self.assertEqual(self.send_media("ok_000003", [outbound_id])[0], 400)   # only uploads may be attached

    def test_caption_rules_with_attachments(self):
        photo = self.upload_ok("photo")["media_id"]
        for text in ("x" * 8001, "a\x00b", None, 5):
            self.assertEqual(self.post("/api/chat/send", {"client_msg_id": "cap_00001", "text": text,
                                                          "attachments": [photo]})[0], 400, text)
        self.assertEqual(self.post("/api/chat/send", raw_body=b'{"client_msg_id":"cap_00002","text":"\\ud800","attachments":["%s"]}' % photo.encode())[0], 400)

    def test_locked_is_checked_before_sidecars(self):
        self.publish_lock_state("locked")
        status, _, body = self.send_media("lock_0001", ["a" * 24])
        self.assertEqual((status, json.loads(body)["error"]), (423, "session_locked"))

    def test_retry_after_failed_spool_uses_logged_attachments(self):
        photo = self.upload_ok("photo")["media_id"]
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk")):
            self.assertEqual(self.send_media("retry_0001", [photo], "first")[0], 500)
        self.assertEqual(len(self.user_msg_events()), 1)
        other = self.upload_ok("photo")["media_id"]
        status, _, body = self.send_media("retry_0001", [other], "different")   # retry content is ignored
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, False))
        [record] = self.spool_records()
        self.assertEqual((record["text"], [item["media_id"] for item in record["attachments"]]), ("first", [photo]))
        self.assertEqual(chat_media_store.read_sidecar(self.chat_dir, other)["state"], "pending")
        markers = [event["meta"] for event in self.log_events() if event["type"] == "notice" and "lock" not in event.get("meta", {})]
        self.assertEqual(markers, [{"undelivered": "retry_0001"}, {"delivered": "retry_0001"}])

    def test_retry_after_restart_reseeds_attachments(self):
        photo = self.upload_ok("photo")["media_id"]
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk")):
            self.assertEqual(self.send_media("restart_01", [photo], "cap")[0], 500)
        chat_endpoints.LEDGER.clear()
        self.assertEqual(self.send_media("restart_01", [], "ignored")[0], 200)
        [record] = self.spool_records()
        self.assertEqual((record["kind"], record["text"], record["attachments"][0]["media_id"]), ("media", "cap", photo))


class MediaReadTest(ChatMediaHttpTestBase):
    def sent_photo(self, data=None):
        data = data or (make_jpeg_header() + bytes(range(256)) * 4)
        media_id = self.upload_ok("photo", data)["media_id"]
        self.assertEqual(self.post("/api/chat/send", {"client_msg_id": "m_" + media_id[:10], "text": "",
                                                      "attachments": [media_id]})[0], 200)
        return media_id, data

    def test_full_get_headers(self):
        media_id, data = self.sent_photo()
        status, headers, body = self.get("/api/chat/media/" + media_id)
        self.assertEqual((status, body), (200, data))
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertEqual(headers["Content-Length"], str(len(data)))
        self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertEqual((headers["X-Content-Type-Options"], headers["Cache-Control"]), ("nosniff", "no-store"))
        self.assertEqual((headers["Content-Disposition"], headers["Accept-Ranges"]), ("inline", "bytes"))
        self.assertEqual(headers["X-Frame-Options"], "DENY")

    def test_head(self):
        media_id, data = self.sent_photo()
        status, headers, body = self.fx.request("HEAD", "/api/chat/media/" + media_id, extra_headers={"Cookie": self.cookie})
        self.assertEqual((status, body, headers["Content-Length"]), (200, b"", str(len(data))))

    def test_single_ranges(self):
        media_id, data = self.sent_photo()
        size = len(data)
        for header, start, end in (("bytes=0-3", 0, 3), ("bytes=10-", 10, size - 1), ("bytes=-5", size - 5, size - 1),
                                   ("bytes=5-999999", 5, size - 1), ("bytes=-99999", 0, size - 1)):
            status, headers, body = self.get("/api/chat/media/" + media_id, headers={"Range": header})
            self.assertEqual(status, 206, header)
            self.assertEqual(body, data[start:end + 1], header)
            self.assertEqual(headers["Content-Range"], "bytes %d-%d/%d" % (start, end, size))
            self.assertEqual(headers["Content-Length"], str(end - start + 1))

    def test_unsatisfiable_and_multi_ranges_are_416(self):
        media_id, data = self.sent_photo()
        for header in ("bytes=0-1,3-4", "bytes=%d-" % len(data), "bytes=5-2", "bytes=-0", "bytes=-", "items=0-1",
                       "bytes=abc", "bytes=1-2\r\n"[:-2] + " x"):
            status, headers, _ = self.get("/api/chat/media/" + media_id, headers={"Range": header})
            self.assertEqual(status, 416, header)
            self.assertEqual(headers["Content-Range"], "bytes */%d" % len(data))

    def test_not_served(self):
        document = self.upload_ok("document", b"secret text", "&name=n.txt")["media_id"]
        self.assertEqual(self.post("/api/chat/send", {"client_msg_id": "doc_00001", "text": "",
                                                      "attachments": [document]})[0], 200)
        pending = self.upload_ok("photo")["media_id"]
        media_id, _ = self.sent_photo()
        unknown = self.fx.request("GET", "/api/nope", extra_headers={"Cookie": self.cookie})[2]
        for path in (document, pending, media_id.upper(), media_id + "0", media_id + "%0A", "../" + media_id, "f" * 24):
            status, _, body = self.get("/api/chat/media/" + path)
            self.assertEqual(status, 404, path)
            self.assertNotIn(b"secret", body)
        self.assertEqual(self.get("/api/chat/media/" + document)[2], unknown)

    def test_symlinked_or_swapped_content_is_404(self):
        media_id, data = self.sent_photo()
        sidecar = chat_media_store.read_sidecar(self.chat_dir, media_id)
        content = chat_media_store.content_path(self.chat_dir, sidecar)
        secret = self.chat_dir.parent / "outside.txt"
        secret.write_bytes(b"S" * len(data))
        content.unlink()
        os.symlink(str(secret), str(content))
        status, _, body = self.get("/api/chat/media/" + media_id)
        self.assertEqual(status, 404)
        self.assertNotIn(b"SSSS", body)

    def test_outbound_video_served_with_sidecar_mime(self):
        source = self.chat_dir.parent / "clip.mp4"
        source.write_bytes(make_mp4())
        media_id = chat_media_store.store_outbound_media(self.chat_dir, source, "clip")["meta"]["media_id"]
        status, headers, body = self.get("/api/chat/media/" + media_id, headers={"Range": "bytes=0-"})
        self.assertEqual((status, headers["Content-Type"], body), (206, "video/mp4", source.read_bytes()))

    def test_cross_site_and_gate(self):
        media_id, _ = self.sent_photo()
        self.assertEqual(self.get("/api/chat/media/" + media_id, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.get("/api/chat/media/" + media_id, cookie=False)[0], 401)
