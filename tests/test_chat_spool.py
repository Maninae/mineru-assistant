"""Unit tests for `app/chat_spool.py`: the inbound spool the chat daemon reads (contract 3).

Covers the file name and JSON shape, 0600/0700 modes, atomic placement (nothing
left in `.tmp/`), refusal of unsafe spool dirs, the size cap, and id/kind validation.

Run: python3 -m pytest tests/test_chat_spool.py -q
"""

import json
import os
import re
import stat
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

import chat_spool  # noqa: E402


def make_chat_dir(tmp_path: Path) -> Path:
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir(mode=0o700)
    os.chmod(chat_dir, 0o700)
    return chat_dir


def test_text_item_shape_name_and_modes(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    name = chat_spool.write_spool_item(chat_dir, "text", "msg_abc12345", text="hello", user_msg_seq=7,
                                       now_epoch=1766400000.5)
    assert name == "1766400000500-msg_abc12345.json"
    path = chat_dir / "inbound" / name
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record == {"v": 1, "kind": "text", "client_msg_id": "msg_abc12345", "received_at": 1766400000.5,
                      "user_msg_seq": 7, "text": "hello"}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(chat_dir / "inbound").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(chat_dir / "inbound" / ".tmp").st_mode) == 0o700
    assert list((chat_dir / "inbound" / ".tmp").iterdir()) == []


def test_pause_has_no_text_and_null_seq(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    name = chat_spool.write_spool_item(chat_dir, "pause", "pause_0001")
    assert re.match(r"^\d{13}-pause_0001\.json$", name)
    record = json.loads((chat_dir / "inbound" / name).read_text())
    assert record["kind"] == "pause" and "text" not in record and record["user_msg_seq"] is None


@pytest.mark.parametrize("kind,text", [("text", None), ("unlock", None), ("pause", "x"), ("nope", "x")])
def test_kind_and_text_must_agree(tmp_path, kind, text):
    with pytest.raises(chat_spool.ChatSpoolError):
        chat_spool.write_spool_item(make_chat_dir(tmp_path), kind, "abcdefgh", text=text)


@pytest.mark.parametrize("bad_id", ["short", "has space here", "../../etc/passwd", "a" * 65, None, 12345678])
def test_bad_client_ids_are_refused(tmp_path, bad_id):
    with pytest.raises(chat_spool.ChatSpoolError):
        chat_spool.write_spool_item(make_chat_dir(tmp_path), "text", bad_id, text="hi")


def test_oversize_item_is_refused(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    with pytest.raises(chat_spool.ChatSpoolError):
        chat_spool.write_spool_item(chat_dir, "text", "abcdefgh", text="x" * chat_spool.MAX_SPOOL_FILE_BYTES)
    assert not (chat_dir / "inbound").exists() or list((chat_dir / "inbound").glob("*.json")) == []


def test_loose_or_symlinked_inbound_dir_is_refused(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    (chat_dir / "inbound").mkdir()
    os.chmod(chat_dir / "inbound", 0o755)
    with pytest.raises(PermissionError):
        chat_spool.write_spool_item(chat_dir, "text", "abcdefgh", text="hi")
    (tmp_path / "second").mkdir()
    other_chat_dir = make_chat_dir(tmp_path / "second")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (other_chat_dir / "inbound").symlink_to(elsewhere)
    with pytest.raises(PermissionError):
        chat_spool.write_spool_item(other_chat_dir, "text", "abcdefgh", text="hi")
    assert list(elsewhere.iterdir()) == []


def test_loose_chat_dir_is_refused(tmp_path):
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    os.chmod(chat_dir, 0o750)
    with pytest.raises(PermissionError):
        chat_spool.write_spool_item(chat_dir, "text", "abcdefgh", text="hi")


def test_failed_write_leaves_no_temp_file(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    with mock.patch.object(chat_spool.os, "fsync", side_effect=OSError("disk gone")):
        with pytest.raises(OSError):
            chat_spool.write_spool_item(chat_dir, "unlock", "unlock_01", text="secret-pass")
    assert list((chat_dir / "inbound" / ".tmp").iterdir()) == []
    assert list((chat_dir / "inbound").glob("*.json")) == []
    with mock.patch.object(chat_spool.os, "replace", side_effect=OSError("rename failed")):
        with pytest.raises(OSError):
            chat_spool.write_spool_item(chat_dir, "text", "text_0001", text="hi")
    assert list((chat_dir / "inbound" / ".tmp").iterdir()) == []


@pytest.mark.parametrize("bad_id", ["abcdefgh\n", "abcdefgh\r\n", "\nabcdefgh"])
def test_trailing_or_leading_newline_ids_are_invalid(bad_id):
    assert not chat_spool.is_valid_client_id(bad_id)
