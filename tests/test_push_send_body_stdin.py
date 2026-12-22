"""Tests for scripts/push_send.py's `--body-stdin` flag and the Declarative Web Push payload.

- `--body` and `--body-stdin` are mutually exclusive and one is required; a stdin
  body reaches send_all intact (argv never carries it).
- Without MINERU_PUSH_BASE_URL the payload is exactly the legacy {title, body, url, tag}.
- With an https base URL it also carries `"web_push": 8030` and a `notification` dict
  whose `navigate` is absolute; a non-https or malformed base falls back to legacy.
- Oversized bodies are trimmed (in both copies) to fit MAX_PLAINTEXT_BYTES; title,
  url and tag survive.

Nothing here reads the Keychain or sends a push: send_all is faked.

Run: python3 -m pytest tests/test_push_send_body_stdin.py -q
"""

import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import push_send  # noqa: E402


def test_module_is_the_worktree_copy():
    assert Path(push_send.__file__).resolve().parent == Path(__file__).resolve().parent.parent / "scripts"


def test_body_sources_are_mutually_exclusive_and_required():
    with pytest.raises(SystemExit):
        push_send.parse_args(["--title", "t"])
    with pytest.raises(SystemExit):
        push_send.parse_args(["--title", "t", "--body", "b", "--body-stdin"])
    assert push_send.parse_args(["--title", "t", "--body-stdin"]).body_stdin is True


def test_main_reads_the_body_from_stdin():
    fake_stdin = mock.Mock(buffer=io.BytesIO("private reply \u2014 text\n".encode("utf-8")))
    with mock.patch.object(push_send, "send_all", return_value=0) as fake_send, \
            mock.patch.object(push_send.sys, "stdin", fake_stdin):
        assert push_send.main(["--title", "T", "--body-stdin", "--url", "#chat", "--tag", "chat"]) == 0
    fake_send.assert_called_once_with(title="T", body="private reply \u2014 text", url="#chat", tag="chat")


def test_stdin_read_is_bounded():
    huge = io.BytesIO(b"x" * (push_send.MAX_STDIN_BODY_BYTES * 3))
    assert len(push_send.read_body_from_stdin(huge)) == push_send.MAX_STDIN_BODY_BYTES


def test_legacy_payload_unchanged_without_base_url():
    payload = json.loads(push_send.build_push_payload_bytes("T", "B", "#chat", "chat"))
    assert payload == {"title": "T", "body": "B", "url": "#chat", "tag": "chat"}


def test_declarative_payload_with_base_url():
    base = push_send.resolve_declarative_base_url("https://app.example.ts.net/ignored/path")
    assert base == "https://app.example.ts.net/"
    payload = json.loads(push_send.build_push_payload_bytes("T", "B", "#chat", "chat", base_url=base))
    assert payload["web_push"] == 8030
    assert payload["notification"] == {"title": "T", "body": "B", "navigate": "https://app.example.ts.net/#chat", "tag": "chat"}
    assert (payload["title"], payload["body"], payload["url"], payload["tag"]) == ("T", "B", "#chat", "chat")
    no_url = json.loads(push_send.build_push_payload_bytes("T", "B", None, None, base_url=base))
    assert no_url["notification"]["navigate"] == "https://app.example.ts.net/"


@pytest.mark.parametrize("raw", [None, "", "  ", "http://app.example", "app.example", "https://", "/relative"])
def test_bad_base_url_means_legacy_only(raw):
    assert push_send.resolve_declarative_base_url(raw) is None


@pytest.mark.parametrize("base_url", [None, "https://app.example.ts.net/"])
def test_oversized_body_is_trimmed_to_fit(base_url):
    body = "\u00e9\u4e2d" * 3000
    encoded = push_send.build_push_payload_bytes("Title", body, "#chat", "chat", base_url=base_url)
    assert len(encoded) <= push_send.MAX_PLAINTEXT_BYTES
    payload = json.loads(encoded)
    assert payload["body"].endswith("...") and payload["title"] == "Title" and payload["url"] == "#chat"
    if base_url:
        assert payload["notification"]["body"] == payload["body"]
        assert payload["notification"]["navigate"] == "https://app.example.ts.net/#chat"
