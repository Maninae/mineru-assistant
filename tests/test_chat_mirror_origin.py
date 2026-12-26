#!/usr/bin/env python3
"""Sidecar origin `mirror` (Telegram photos the daemon copies into the media store).

Covers: the cross-repo fixture is accepted next to a matching content file; every mirror
rule (photo only, JPEG pair, sent, no client_msg_id, integer dimensions); the media route
serves a mirror item like outbound; a web send can never reference one; retention and the
upload-time admission count mirror bytes with sent/outbound.

Run: python3 -m pytest tests/test_chat_mirror_origin.py -q
"""

import email.message
import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

import chat_attachments  # noqa: E402
from lib import chat_media_admission, chat_media_store, chat_media_sweep  # noqa: E402
from lib.chat_media_sidecar import read_sidecar, sidecar_path, validate_sidecar  # noqa: E402

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "mirror_sidecar_v1.json"
FIXTURE_MEDIA_ID = "0123456789abcdef01234567"


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    chat_media_store.ensure_media_dir(directory)
    return directory


def fixture_record():
    return json.loads(FIXTURE_PATH.read_text(encoding="ascii"))


def write_private(path: Path, data: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def place_mirror_item(chat_dir: Path, record: dict, content_size: int = None) -> None:
    """Write content + sidecar the way the daemon does (content first, sidecar last)."""
    size = record["size"] if content_size is None else content_size
    media_dir = chat_dir / "media"
    write_private(media_dir / (record["media_id"] + record["ext"]), b"\xff\xd8\xff" + b"\x00" * (size - 3))
    write_private(sidecar_path(chat_dir, record["media_id"]),
                  json.dumps(record, separators=(",", ":")).encode("ascii"))


def test_fixture_is_the_contract_shape():
    record = fixture_record()
    assert record == {
        "v": 1, "media_id": FIXTURE_MEDIA_ID, "kind": "photo", "mime": "image/jpeg", "ext": ".jpg",
        "size": 1234, "created": 1767000000.0, "origin": "mirror", "state": "sent", "client_msg_id": None,
        "duration_s": None, "width": 640, "height": 480, "name": None,
    }


def test_read_sidecar_accepts_what_the_daemon_writes(chat_dir):
    media_dir = chat_dir / "media"
    write_private(media_dir / (FIXTURE_MEDIA_ID + ".jpg"), b"\xff\xd8\xff" + b"\x00" * 1231)
    write_private(sidecar_path(chat_dir, FIXTURE_MEDIA_ID), FIXTURE_PATH.read_bytes())
    sidecar = read_sidecar(chat_dir, FIXTURE_MEDIA_ID)
    assert sidecar is not None and sidecar["origin"] == "mirror"
    fd, size = chat_media_store.open_content(chat_dir, sidecar)
    os.close(fd)
    assert size == 1234


@pytest.mark.parametrize("change", [
    {"kind": "video", "mime": "video/mp4", "ext": ".mp4"},
    {"kind": "voice", "mime": "audio/mp4", "ext": ".m4a", "width": None, "height": None, "duration_s": 3.0},
    {"mime": "image/png", "ext": ".png"},
    {"state": "pending"},
    {"client_msg_id": "web_msg_0001"},
    {"width": None},
    {"height": None},
    {"name": "photo.jpg"},
    {"origin": "telegram"},
])
def test_mirror_rules(change):
    record = dict(fixture_record(), **change)
    assert validate_sidecar(record, FIXTURE_MEDIA_ID) is None


def test_a_web_send_can_never_reference_a_mirror_item(chat_dir):
    place_mirror_item(chat_dir, fixture_record())
    with pytest.raises(chat_attachments.BadAttachments):
        chat_attachments.resolve_attachments(chat_dir, [FIXTURE_MEDIA_ID], "web_msg_0001")


def test_mark_sent_refuses_a_mirror_item(chat_dir):
    place_mirror_item(chat_dir, fixture_record())
    with pytest.raises(chat_media_store.MediaRejected):
        chat_media_store.mark_sent(chat_dir, FIXTURE_MEDIA_ID, "web_msg_0001")


def test_retention_expires_a_month_old_mirror_item(chat_dir):
    record = dict(fixture_record(), created=time.time() - 31 * 24 * 3600)
    place_mirror_item(chat_dir, record)
    counts = chat_media_store.sweep_media(chat_dir, time.time())
    assert counts["expired"] == 1
    assert read_sidecar(chat_dir, FIXTURE_MEDIA_ID) is None


def test_retention_keeps_a_recent_mirror_item(chat_dir):
    place_mirror_item(chat_dir, dict(fixture_record(), created=round(time.time() - 3600 * 2, 3)))
    counts = chat_media_store.sweep_media(chat_dir, time.time())
    assert counts["expired"] == 0 and counts["orphans"] == 0
    assert read_sidecar(chat_dir, FIXTURE_MEDIA_ID) is not None


def test_mirror_bytes_count_against_the_sent_budget(chat_dir):
    now = time.time()
    record = dict(fixture_record(), created=round(now - 3 * 3600, 3))
    place_mirror_item(chat_dir, record)
    old_time = now - 3 * 3600
    os.utime(sidecar_path(chat_dir, FIXTURE_MEDIA_ID), (old_time, old_time))
    with mock.patch.object(chat_media_sweep, "STORE_BUDGET_BYTES", 100):
        counts = chat_media_store.sweep_media(chat_dir, now)
    assert counts["over_budget"] == 1


def test_admission_counts_mirror_bytes_in_the_whole_store(chat_dir):
    place_mirror_item(chat_dir, fixture_record())
    verdict = chat_media_admission.admit_upload(chat_dir, 100, time.time(), pending_budget=10 ** 9,
                                                store_ceiling=1234 + 99)
    assert verdict == "store_full"
    assert chat_media_admission.admit_upload(chat_dir, 100, time.time(), pending_budget=10 ** 9,
                                             store_ceiling=1234 + 100) is None


def test_media_route_serves_a_mirror_item(chat_dir):
    import chat_media_endpoint
    import unlock_gate
    place_mirror_item(chat_dir, fixture_record())
    match = chat_media_endpoint_match(FIXTURE_MEDIA_ID)
    with mock.patch.object(chat_media_endpoint, "CHAT_DIR", chat_dir), \
            mock.patch.object(unlock_gate, "GATE_ENABLED_CACHE", True):
        response = chat_media_endpoint.handle_chat_media(match, {}, headers=email.message.Message())
    assert not isinstance(response, tuple), "expected a streaming response, got %r" % (response[:1],)
    assert response.status == 200
    if response.release is not None:
        response.release()


def chat_media_endpoint_match(media_id):
    import re
    return re.compile(r"^/api/chat/media/(?P<media_id>[^/]+)/?$").match("/api/chat/media/" + media_id)
