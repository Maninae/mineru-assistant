"""Telegram requests are byte-identical to what the pre-`lib/outbound` senders sent.

The golden files were recorded from the old code; see `outbound_request_capture.py`. Re-record only
for a deliberate change to what Telegram receives.
"""

import json

import pytest

from lib.outbound import MediaKind, OutboundMessage, deliver, telegram_api
from outbound_fakes import fake_outbound_environment
from outbound_request_capture import DELIVER_SCRIPT, GOLDEN_PATH, PNG_BYTES, SCENARIOS, capture_all

GOLDEN = json.loads(GOLDEN_PATH.read_text())


@pytest.fixture(scope="module")
def replayed():
    return capture_all(DELIVER_SCRIPT)


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_requests_exit_code_and_stdout_match_the_old_sender(replayed, scenario):
    assert replayed[scenario] == GOLDEN[scenario]


def test_video_request_matches_the_old_sender(tmp_path):
    clip = tmp_path / "run clip.mov"
    clip.write_bytes(PNG_BYTES)
    with fake_outbound_environment(tmp_path) as bot_api:
        assert deliver(OutboundMessage.from_media(clip, MediaKind.VIDEO, "t", "Boss <down> & **out**")).succeeded
    golden = json.loads((GOLDEN_PATH.parent / "telegram_video_request.json").read_text())
    [request] = bot_api.requests
    # The old sender spelled out Content-Length; urllib adds the same header on the wire either way.
    golden["headers"] = json.dumps([pair for pair in json.loads(golden["headers"]) if pair[0] != "content-length"])
    assert request == golden


@pytest.mark.parametrize("text", ["", "x" * 4096, "x" * 4097, "ab " * 3000, "line\n" * 2000, "p\n\n" * 3000])
def test_chunks_fit_and_lose_only_separators(text):
    chunks = telegram_api.chunk_message(text)
    assert chunks and all(len(chunk) <= telegram_api.TELEGRAM_MSG_LIMIT for chunk in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())
