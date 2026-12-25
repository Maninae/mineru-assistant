#!/usr/bin/env python3
"""Access-line redaction and upload-time storage room, against the real dispatcher.

- The access line never carries an upload's file name, however the request line is spelled.
- At the pending ceiling a stale never-sent upload makes room; the whole-store ceiling is 507.

Run: python3 -m pytest tests/test_chat_media_access_line_and_room.py -q
"""

import json
import os
import socket
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_media_upload import ChatMediaHttpTestBase  # noqa: E402
from test_chat_media_helpers import make_jpeg_header  # noqa: E402

import server as server_module  # noqa: E402
from lib import chat_media_store  # noqa: E402

ITEM_SIZE = len(make_jpeg_header())


class AccessLineTest(ChatMediaHttpTestBase):
    def send_raw_request_line(self, request_line):
        sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=10)
        lines = [request_line, "Host: 127.0.0.1:%d" % self.fx.port, "Content-Length: 5"]
        lines += ["%s: %s" % item for item in self.upload_headers().items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\nhello").encode("latin-1"))
        response = self.read_response(sock)
        sock.close()
        return response

    def test_request_line_whitespace_cannot_leak_the_file_name(self):
        target = "/api/chat/upload?kind=document&name=CANARY%s.txt"
        for separator_before, separator_after, tag in (("  ", " ", "DOUBLESPACE"), ("\t", "\t", "TAB"),
                                                       (" \x1c", " ", "FS")):
            line = "POST" + separator_before + target % tag + separator_after + "HTTP/1.1"
            response = self.send_raw_request_line(line)
            self.assertIn(b" 200 ", response.split(b"\r\n")[0], tag)
        time.sleep(0.1)
        self.assertNotIn("CANARY", "\n".join(self.log_lines))

    def test_a_double_slash_upload_path_is_redacted_as_the_router_saw_it(self):
        for prefix, tag in (("//", "DSLASH"), ("///", "TSLASH")):
            response = self.send_raw_request_line("POST %sapi/chat/upload?kind=document&name=CANARY%s.txt HTTP/1.1"
                                                  % (prefix, tag))
            self.assertIn(b" 200 ", response.split(b"\r\n")[0], tag)
        time.sleep(0.1)
        joined = "\n".join(self.log_lines)
        self.assertNotIn("CANARY", joined)
        self.assertIn('"POST /api/chat/upload?... HTTP/1.1" 200', joined)

    def test_routed_access_line_keeps_other_queries(self):
        split = server_module.split_request_target("/api/chat/events?tail=300")
        self.assertEqual(server_module.access_line_for_routed_request("GET", split, "HTTP/1.1"),
                         "GET /api/chat/events?tail=300 HTTP/1.1")

    def test_redaction_splits_like_the_stdlib_parser(self):
        for line in ("POST  /api/chat/upload?name=a.txt HTTP/1.1", "POST\t/api/chat/upload?name=a.txt\tHTTP/1.1",
                     "POST \x1c/api/chat/upload?name=a.txt HTTP/1.1", "POST /api/chat/upload?name=a.txt\x0bHTTP/1.1"):
            self.assertEqual(server_module.redact_request_line(line), "POST /api/chat/upload?... HTTP/1.1", repr(line))
        self.assertEqual(server_module.redact_request_line("GET /api/chat/events?tail=300 HTTP/1.1"),
                         "GET /api/chat/events?tail=300 HTTP/1.1")


class StorageRoomTest(ChatMediaHttpTestBase):
    def age_pending(self, media_id, minutes):
        record = dict(chat_media_store.read_sidecar(self.chat_dir, media_id), created=time.time() - minutes * 60)
        chat_media_store.write_sidecar(self.chat_dir, record)

    def test_a_stale_pending_upload_makes_room_at_the_ceiling(self):
        with mock.patch.object(chat_media_store, "PENDING_BUDGET_BYTES", 2 * ITEM_SIZE):
            old = self.upload_ok()
            self.upload_ok()
            status, _, body = self.upload("photo", make_jpeg_header())
            self.assertEqual((status, json.loads(body)["error"]), (507, "too many unsent uploads"))
            self.age_pending(old["media_id"], 11)
            self.assertEqual(self.upload_ok()["kind"], "photo")
        self.assertIsNone(chat_media_store.read_sidecar(self.chat_dir, old["media_id"]))

    def test_the_whole_store_ceiling_is_507_media_store_full(self):
        self.upload_ok()
        with mock.patch.object(chat_media_store, "STORE_HARD_CEILING_BYTES", ITEM_SIZE + ITEM_SIZE // 2):
            status, _, body = self.upload("photo", make_jpeg_header())
        self.assertEqual((status, json.loads(body)["error"]), (507, "media store full"))
        self.assertTrue(any("hard ceiling" in line for line in self.log_lines))
