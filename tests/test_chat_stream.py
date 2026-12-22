#!/usr/bin/env python3
"""SSE tests for `GET /api/chat/stream` (contract 8) against a real server on an ephemeral port.

Reuses test_chat_endpoints.ChatHttpTestBase (gate on, real cookie, tempdir chat dir)
with the stream's timings shrunk: heartbeat 0.3 s, poll 20 ms, cap configurable.

Covers: headers (event-stream, no Content-Length, no-store, X-Accel-Buffering,
security headers), first bytes (retry, then hello with last_seq), catch-up after
`after` in order, live events, named heartbeats, Last-Event-ID winning when larger,
cookie revocation closing the stream, the max-streams 503, and the duration cap.

Run: python3 -m pytest tests/test_chat_stream.py -q
"""

import http.client
import json
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402

import chat_stream  # noqa: E402
import unlock_gate  # noqa: E402
from lib import chat_event_log  # noqa: E402

READ_TIMEOUT_SECONDS = 5


class SseReader:
    """Opens one stream and parses frames off the raw socket."""

    def __init__(self, port, path, headers):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=READ_TIMEOUT_SECONDS)
        self.conn.request("GET", path, headers=headers)
        self.response = self.conn.getresponse()

    def read_frame(self):
        """Next frame as a dict of field -> value; None at end of stream."""
        fields = {}
        while True:
            line = self.response.fp.readline()
            if not line:
                return None
            line = line.decode("utf-8").rstrip("\n")
            if line == "":
                if fields and set(fields) != {"retry"}:   # the retry preamble is not an event
                    return fields
                fields = {}
                continue
            name, _, value = line.partition(": ")
            fields[name] = value

    def read_until(self, predicate, max_frames=50):
        frames = []
        for _ in range(max_frames):
            frame = self.read_frame()
            if frame is None:
                return frames, False
            frames.append(frame)
            if predicate(frame):
                return frames, True
        return frames, False

    def close(self):
        self.response.close()   # the response's file holds the socket open until closed too
        self.conn.close()


class ChatStreamTest(ChatHttpTestBase):
    def setUp(self):
        super().setUp()
        for name, value in (("HEARTBEAT_SECONDS", 0.3), ("STREAM_POLL_SECONDS", 0.02), ("MAX_STREAM_SECONDS", 30.0)):
            patcher = mock.patch.object(chat_stream, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.readers = []

    def tearDown(self):
        for reader in self.readers:
            reader.close()
        # A server-side stream notices the closed client at its next write; wait so no
        # stream thread outlives this test (it would re-probe the gate after teardown).
        self.wait_for_streams_to_end()
        super().tearDown()

    def wait_for_streams_to_end(self, timeout_seconds=5.0):
        deadline = time.monotonic() + timeout_seconds
        while chat_stream.STREAM_SLOTS.active_count and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(chat_stream.STREAM_SLOTS.active_count, 0, "a stream thread outlived its client")

    def open_stream(self, query="", extra_headers=None):
        headers = {"Host": "127.0.0.1:%d" % self.fx.port, "Cookie": self.cookie, "Accept": "text/event-stream"}
        headers.update(extra_headers or {})
        reader = SseReader(self.fx.port, "/api/chat/stream" + query, headers)
        self.readers.append(reader)
        return reader

    def append(self, event_type="notice", body="b"):
        return chat_event_log.append_event(self.chat_dir, event_type, "webchat", body=body)

    def test_headers_and_first_frames(self):
        self.append()
        reader = self.open_stream("?after=1")
        response = reader.response
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))
        self.assertEqual(response.fp.readline(), b"retry: 3000\n")
        self.assertEqual(response.fp.readline(), b"\n")
        hello = reader.read_frame()
        self.assertEqual(hello, {"event": "hello", "data": '{"last_seq":1,"lock":null}'})

    def test_hello_carries_the_lock_state(self):
        chat_event_log.append_event(self.chat_dir, "notice", "webchat", body="help", meta={"lock": "locked"})
        reader = self.open_stream()
        self.assertEqual(json.loads(reader.read_frame()["data"]), {"last_seq": 1, "lock": "locked"})

    def test_catch_up_live_events_and_heartbeat_in_order(self):
        for index in range(4):
            self.append(body="old%d" % index)
        reader = self.open_stream("?after=2")
        self.assertEqual(reader.read_frame()["event"], "hello")
        first = reader.read_frame()
        second = reader.read_frame()
        self.assertEqual([(first["id"], first["event"]), (second["id"], second["event"])], [("3", "chat"), ("4", "chat")])
        self.assertEqual(json.loads(second["data"])["body"], "old3")
        self.append("bubble_final", body="line one\nline two")
        frames, found = reader.read_until(lambda frame: frame.get("event") == "chat")
        self.assertTrue(found)
        live = json.loads(frames[-1]["data"])
        self.assertEqual((frames[-1]["id"], live["body"]), ("5", "line one\nline two"))
        frames, found = reader.read_until(lambda frame: frame.get("event") == "hb")
        self.assertTrue(found)
        self.assertIn("ts", json.loads(frames[-1]["data"]))
        self.assertNotIn("id", frames[-1])

    def test_last_event_id_wins_when_larger(self):
        for _ in range(5):
            self.append()
        reader = self.open_stream("?after=1", {"Last-Event-ID": "4"})
        reader.read_frame()   # hello
        self.assertEqual(reader.read_frame()["id"], "5")
        reader = self.open_stream("?after=3", {"Last-Event-ID": "1"})
        reader.read_frame()
        self.assertEqual(reader.read_frame()["id"], "4")

    def test_no_after_streams_only_new_events(self):
        self.append()
        reader = self.open_stream()
        reader.read_frame()   # hello
        self.append(body="new")
        frames, found = reader.read_until(lambda frame: frame.get("event") == "chat")
        self.assertTrue(found)
        self.assertEqual(frames[-1]["id"], "2")

    def test_revoked_cookie_closes_the_stream(self):
        reader = self.open_stream("?after=0")
        reader.read_frame()   # hello
        token = self.cookie.split("=", 1)[1]
        self.assertTrue(unlock_gate.invalidate_token(token))
        started = time.monotonic()
        frames, _ = reader.read_until(lambda frame: False)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertTrue(all(frame.get("event") != "chat" for frame in frames))

    def test_ninth_stream_is_503(self):
        with mock.patch.object(chat_stream, "MAX_CONCURRENT_STREAMS", 2):
            for _ in range(2):
                reader = self.open_stream()
                self.assertEqual(reader.read_frame()["event"], "hello")
            status, headers, _ = self.get("/api/chat/stream")
            self.assertEqual(status, 503)
            self.assertEqual(headers["Cache-Control"], "no-store")
            for reader in self.readers:
                reader.close()
            self.wait_for_streams_to_end()   # a closed client frees its slot at the next write

    def test_stream_ends_at_the_duration_cap(self):
        with mock.patch.object(chat_stream, "MAX_STREAM_SECONDS", 0.5):
            reader = self.open_stream()
            started = time.monotonic()
            frames, _ = reader.read_until(lambda frame: False)
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertEqual(frames[0]["event"], "hello")
        self.wait_for_streams_to_end(timeout_seconds=2.0)

    def test_bad_after_is_400(self):
        status, _, _ = self.get("/api/chat/stream?after=-3")
        self.assertEqual(status, 400)


def test_resolve_start_seq_rules():
    assert chat_stream.resolve_start_seq({}, {}, 9) == 9
    assert chat_stream.resolve_start_seq({"after": ["3"]}, {}, 9) == 3
    assert chat_stream.resolve_start_seq({"after": ["3"]}, {"Last-Event-ID": "7"}, 9) == 7
    assert chat_stream.resolve_start_seq({}, {"Last-Event-ID": "junk"}, 9) == 9
    assert chat_stream.resolve_start_seq({"after": ["x"]}, {}, 9) is None
