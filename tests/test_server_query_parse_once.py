#!/usr/bin/env python3
"""The dispatcher parses each query string once (audit r2 n9); strict handlers still see blanks.

Run: python3 -m pytest tests/test_server_query_parse_once.py -q
"""

import sys
import urllib.parse
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402

import server  # noqa: E402


@pytest.mark.parametrize("raw", ["", "a=1", "a=&b=2", "a", "&=", "a=1&a=&a=3", "x=%20&y=", "k=v;w", "=v&z"])
def test_derived_view_matches_the_default_parse(raw):
    strict = urllib.parse.parse_qs(raw, keep_blank_values=True)
    assert server.drop_blank_query_values(strict) == urllib.parse.parse_qs(raw)


class QueryParsedOnceTests(ChatHttpTestBase):

    def test_one_parse_per_request(self):
        calls = []
        real = urllib.parse.parse_qs

        def counting(*args, **kwargs):
            calls.append(kwargs.get("keep_blank_values", False))
            return real(*args, **kwargs)

        with mock.patch.object(server.urllib.parse, "parse_qs", counting):
            status = self.get("/api/chat/history?before_seq=5&limit=")[0]
            self.assertEqual(status, 400)
            self.assertEqual(len(calls), 1)
            calls.clear()
            self.get("/api/chat/events?after=0&limit=")
            self.assertEqual(len(calls), 1)
