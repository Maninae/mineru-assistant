#!/usr/bin/env python3
"""The transcript import CLI (`scripts/chat_history_import/`): parsing, dedupe, merge, modes, exit codes.

Every transcript here is synthetic (names "Pat" and "Helper").

Run: python3 -m pytest tests/test_chat_history_import.py -q
"""

import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
ENGINE_ROOT = TESTS_DIR.parent
sys.path.insert(0, str(TESTS_DIR))
import _app_test_setup  # noqa: E402,F401

sys.path.insert(0, str(ENGINE_ROOT / "scripts"))
from chat_history_import import __main__ as cli  # noqa: E402
from chat_history_import import transcript_parser  # noqa: E402
from lib import chat_event_log  # noqa: E402
from lib import chat_history_store as store  # noqa: E402

from zoneinfo import ZoneInfo  # noqa: E402

UTC = ZoneInfo("UTC")
PREAMBLE = "# Telegram Conversation: {date}\n\n- **Source**: telegram-daemon\n\n## Messages\n\n"


def transcript(directory: Path, date: str, turns, preamble=True) -> Path:
    """Write a transcript the way the daemon's log_conversation does."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("%s_telegram.md" % date)
    text = PREAMBLE.format(date=date) if preamble else ""
    for name, hhmm, body in turns:
        text += "**%s** (%s): %s\n\n" % (name, hhmm, body)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def run(chat_dir, *extra, workspace=None):
    argv = ["--chat-dir", str(chat_dir), "--owner-name", "Pat", "--agent-name", "Helper", "--timezone", "UTC",
            "--workspace", str(workspace or chat_dir.parent / "no-workspace")] + list(extra)
    return cli.main(argv)


def utc_ts(date, hh, mm):
    return datetime.datetime.fromisoformat("%sT%02d:%02d:00+00:00" % (date, hh, mm)).timestamp()


# --- parsing --------------------------------------------------------------------------

def test_parse_shapes(tmp_path):
    path = transcript(tmp_path / "t", "2026-03-04", [
        ("Pat", "09:15", "first line\n\nsecond paragraph"),
        ("Helper", "09:15", "a reply..."),
        ("Pat", "09:15", "[photo] a caption"),
        ("Someone", "09:16", "not ours"),
        ("Pat", "09:17", "[voice] (12s, 300 chars)"),
        ("Pat", "09:17", "[document] <document_filename>notes.pdf</document_filename>"),
        ("Pat", "09:18", "[archive] <archive_filename>a.zip</archive_filename> (2 file(s))"),
        ("Pat", "09:18", "[video] <video_filename>clip.mp4</video_filename>"),
        ("Helper", "09:19", "complete reply"),
        ("Pat", "09:20", "  keep my spaces  "),
    ])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    bodies = [(entry["role"], entry["media_kind"], entry["body"], entry["excerpt"]) for entry in parsed.entries]
    assert bodies == [
        ("owner", None, "first line\n\nsecond paragraph", False),
        ("assistant", None, "a reply...", True),
        ("owner", "photo", "a caption", False),
        ("owner", "voice", "(12s, 300 chars)", False),
        ("owner", "document", "<document_filename>notes.pdf</document_filename>", False),
        ("owner", "document", "<archive_filename>a.zip</archive_filename> (2 file(s))", False),
        ("owner", "video", "<video_filename>clip.mp4</video_filename>", False),
        ("assistant", None, "complete reply", False),
        ("owner", None, "  keep my spaces  ", False),
    ]
    assert parsed.counts["skipped_unknown_name"] == 1 and parsed.header_count == 10
    base = utc_ts("2026-03-04", 9, 15)
    assert [entry["ts"] for entry in parsed.entries[:3]] == [base, base + 0.001, base + 0.002]
    assert parsed.entries[0]["hid"] == store.make_hid("2026-03-04", "09:15", 0, "owner", "first line\n\nsecond paragraph")
    assert all(store.validate_entry(entry) for entry in parsed.entries)


def test_local_time_uses_the_zone(tmp_path):
    path = transcript(tmp_path / "t", "2026-07-01", [("Pat", "12:00", "summer")])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", ZoneInfo("America/Los_Angeles"))
    assert parsed.entries[0]["ts"] == utc_ts("2026-07-01", 19, 0)


def test_unicode_line_separators_do_not_split_bodies(tmp_path):
    path = transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "a\u2028**Helper** (10:00): b")])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert len(parsed.entries) == 1 and parsed.entries[0]["body"] == "a\u2028**Helper** (10:00): b"


def test_bad_header_times_are_body_text(tmp_path):
    path = transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "x\n**Pat** (25:00): not a header")])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [entry["body"] for entry in parsed.entries] == ["x\n**Pat** (25:00): not a header"]


def test_oversize_bodies_are_skipped_not_cut(tmp_path):
    path = transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "x" * (64 * 1024 + 1)), ("Pat", "10:01", "ok")])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [entry["body"] for entry in parsed.entries] == ["ok"] and parsed.counts["skipped_too_long"] == 1


# --- end to end ---------------------------------------------------------------------

def test_dry_run_writes_nothing(chat_dir, tmp_path, capsys):
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "ZZIMPORT-secret-words")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t"), "--dry-run") == 0
    assert sorted(os.listdir(chat_dir)) == []
    output = capsys.readouterr()
    assert "imported: 1" in output.out and "ZZIMPORT" not in output.out + output.err


def test_import_is_idempotent_and_merges(chat_dir, tmp_path, capsys):
    directory = tmp_path / "t"
    transcript(directory, "2026-03-04", [("Pat", "10:00", "one"), ("Helper", "10:01", "two")])
    assert run(chat_dir, "--transcripts", str(directory)) == 0
    first = store.read_imported(chat_dir)
    assert [entry["body"] for entry in first] == ["one", "two"]
    path = store.imported_path(chat_dir)
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    capsys.readouterr()
    assert run(chat_dir, "--transcripts", str(directory)) == 0
    assert "already_imported: 2" in capsys.readouterr().out
    assert store.read_imported(chat_dir) == first
    transcript(directory, "2026-03-05", [("Pat", "08:00", "three")])
    assert run(chat_dir, "--transcripts", str(directory)) == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["one", "two", "three"]


def test_two_versions_of_a_date_keep_the_longer(chat_dir, tmp_path):
    transcript(tmp_path / "a", "2026-03-04", [("Pat", "10:00", "short version")])
    transcript(tmp_path / "b", "2026-03-04", [("Pat", "10:00", "long version"), ("Helper", "10:01", "reply")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "a"), "--transcripts", str(tmp_path / "b")) == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["long version", "reply"]


def test_before_cutoff(chat_dir, tmp_path):
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "keep"), ("Pat", "11:00", "drop")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t"), "--before", "2026-03-04T11:00:00Z") == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["keep"]


def test_remove_moves_the_store_aside(chat_dir, tmp_path, capsys):
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "one")])
    run(chat_dir, "--transcripts", str(tmp_path / "t"))
    assert run(chat_dir, "--remove") == 0
    assert store.read_imported(chat_dir) == []
    assert [name for name in os.listdir(chat_dir / "history") if name.startswith("removed-")]
    assert run(chat_dir, "--remove") == 0


@pytest.mark.parametrize("argv_change,expected", [
    (["--chat-dir", "relative/dir"], 2),
    (["--before", "not a date"], 2),
    (["--timezone", "Mars/Olympus"], 2),
])
def test_bad_arguments_exit_2(chat_dir, tmp_path, argv_change, expected):
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "one")])
    argv = ["--chat-dir", str(chat_dir), "--owner-name", "Pat", "--agent-name", "Helper",
            "--workspace", str(tmp_path), "--transcripts", str(tmp_path / "t")]
    for index in range(0, len(argv_change), 2):
        if argv_change[index] in argv:
            argv[argv.index(argv_change[index]) + 1] = argv_change[index + 1]
        else:
            argv += argv_change[index:index + 2]
    assert cli.main(argv) == expected


def test_bad_file_name_exit_2(chat_dir, tmp_path):
    bad = tmp_path / "notes.md"
    bad.write_text("**Pat** (10:00): x\n", encoding="utf-8")
    assert run(chat_dir, "--transcripts", str(bad)) == 2


def test_missing_chat_dir_is_never_created(tmp_path):
    missing = tmp_path / "absent"
    assert run(missing, "--transcripts", str(tmp_path)) == 2
    assert not missing.exists()


def test_names_default_from_landline_json(chat_dir, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "landline.json").write_text(json.dumps({"user_name": "Pat", "agent_name": "Helper",
                                                         "timezone": "UTC"}), encoding="utf-8")
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "one")])
    argv = ["--chat-dir", str(chat_dir), "--workspace", str(workspace), "--transcripts", str(tmp_path / "t")]
    assert cli.main(argv) == 0
    assert store.read_imported(chat_dir)[0]["ts"] == utc_ts("2026-03-04", 10, 0)
    assert cli.main(["--chat-dir", str(chat_dir), "--workspace", str(tmp_path), "--transcripts",
                     str(tmp_path / "t")]) == 2


# --- dedupe against the web chat ---------------------------------------------------------

def put_event(chat_dir, event_type, origin, ts, body=None, meta=None, turn_id=None):
    event = chat_event_log.append_event(chat_dir, event_type, origin, body=body, meta=meta, turn_id=turn_id)
    # Rewrite ts in place (append_event stamps now): synthetic logs need chosen times.
    path = chat_dir / chat_event_log.LOG_FILENAME
    lines = path.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[-1])
    record["ts"] = ts
    lines[-1] = json.dumps(record)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return event


def test_dedupe_skips_what_the_web_chat_shows(chat_dir, tmp_path, capsys):
    minute = utc_ts("2026-03-04", 10, 0)
    put_event(chat_dir, "user_msg", "webchat", minute + 20, body="typed on the web", meta={"client_msg_id": "web_00000001"})
    put_event(chat_dir, "user_msg", "telegram", minute + 70, body="phone text", meta={"mirror_id": "tg-5"})
    put_event(chat_dir, "user_msg", "telegram", minute + 80, body="", meta={"attachments": [{"kind": "photo"}]})
    put_event(chat_dir, "bubble_final", "webchat", minute + 30, body="Here is the  answer,\n\nwith more", turn_id="t1")
    put_event(chat_dir, "bubble_final", "webchat", minute + 40, body="second bubble", turn_id="t1")
    put_event(chat_dir, "user_msg", "webchat", minute - 4000, body="far away", meta={"client_msg_id": "web_00000002"})
    transcript(tmp_path / "t", "2026-03-04", [
        ("Pat", "10:00", "typed on the web"),
        ("Pat", "10:01", "phone text"),
        ("Pat", "10:01", "[photo] Pat sent this image:"),
        ("Helper", "10:02", "Here is the answer, with more second..."),
        ("Pat", "10:00", "far away"),
        ("Pat", "10:00", "never on the web"),
        ("Helper", "10:02", "a different reply..."),
    ])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 0
    out = capsys.readouterr().out
    assert "skipped_duplicate_owner: 3" in out and "skipped_duplicate_assistant: 1" in out
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == [
        "far away", "never on the web", "a different reply..."]


def test_dedupe_reads_archives(chat_dir, tmp_path):
    minute = utc_ts("2026-03-04", 10, 0)
    archive = chat_dir / "archive"
    archive.mkdir(mode=0o700)
    record = {"v": 1, "seq": 3, "ts": minute, "type": "user_msg", "origin": "webchat", "body": "archived"}
    (archive / "events-20260304-100500-seq3.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "archived"), ("Pat", "10:00", "fresh")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["fresh"]


# --- the documented command, on the app's interpreter ------------------------------------

@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="needs the system python3")
def test_documented_command_runs_on_system_python(chat_dir, tmp_path):
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "one")])
    env = dict(os.environ, PYTHONPATH="%s:%s" % (ENGINE_ROOT / "scripts", ENGINE_ROOT))
    completed = subprocess.run(
        ["/usr/bin/python3", "-m", "chat_history_import", "--chat-dir", str(chat_dir), "--transcripts",
         str(tmp_path / "t"), "--owner-name", "Pat", "--agent-name", "Helper", "--timezone", "America/Los_Angeles",
         "--workspace", str(tmp_path)],
        capture_output=True, text=True, env=env, timeout=60, cwd=str(tmp_path),
    )
    assert completed.returncode == 0, completed.stderr
    assert "imported: 1" in completed.stdout
    assert len(store.read_imported(chat_dir)) == 1


# --- review round 1: one-to-one dedupe, exact assistant match, CRLF / BOM / DST, --remove -------

def test_one_web_message_hides_at_most_one_entry(chat_dir, tmp_path, capsys):
    minute = utc_ts("2026-03-04", 10, 0)
    put_event(chat_dir, "user_msg", "webchat", minute + 90, body="ok", meta={"client_msg_id": "web_00000003"})
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "ok"), ("Pat", "10:01", "ok")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 0
    assert "skipped_duplicate_owner: 1" in capsys.readouterr().out
    kept = store.read_imported(chat_dir)
    # The nearer entry (10:01, the web message's own minute) is the one absorbed.
    assert [(entry["body"], entry["ts"]) for entry in kept] == [("ok", minute)]


def test_one_web_voice_note_hides_at_most_one_entry(chat_dir, tmp_path):
    minute = utc_ts("2026-03-04", 10, 0)
    put_event(chat_dir, "user_msg", "webchat", minute + 5, body="",
              meta={"client_msg_id": "web_00000004", "attachments": [{"kind": "voice"}]})
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "[voice] (3s, 10 chars)"),
                                              ("Pat", "10:01", "[voice] (4s, 12 chars)")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["(4s, 12 chars)"]


def test_one_web_turn_hides_at_most_one_assistant_entry(chat_dir, tmp_path):
    minute = utc_ts("2026-03-04", 10, 0)
    put_event(chat_dir, "bubble_final", "webchat", minute + 10, body="Same words here and more", turn_id="t9")
    transcript(tmp_path / "t", "2026-03-04", [("Helper", "10:00", "Same words here..."),
                                              ("Helper", "10:01", "Same words here...")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 0
    assert len(store.read_imported(chat_dir)) == 1


def test_short_complete_reply_needs_an_exact_match(chat_dir, tmp_path):
    minute = utc_ts("2026-03-04", 10, 0)
    put_event(chat_dir, "bubble_final", "webchat", minute + 10, body="Done. And then a lot more text", turn_id="t1")
    put_event(chat_dir, "bubble_final", "webchat", minute + 20, body="All  set.\n", turn_id="t2")
    transcript(tmp_path / "t", "2026-03-04", [("Helper", "10:00", "Done."), ("Helper", "10:00", "All set.")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["Done."]


def test_crlf_transcripts_parse_like_lf(tmp_path):
    directory = tmp_path / "t"
    directory.mkdir()
    path = directory / "2026-03-04_telegram.md"
    path.write_bytes(b"# Telegram Conversation\r\n\r\n**Pat** (10:00): hi\r\nthere\r\n\r\n**Helper** (10:01): reply...\r\n\r\n")
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [(entry["body"], entry["excerpt"]) for entry in parsed.entries] == [("hi\nthere", False), ("reply...", True)]


def test_a_bom_does_not_hide_the_first_entry(tmp_path):
    directory = tmp_path / "t"
    directory.mkdir()
    path = directory / "2026-03-04_telegram.md"
    path.write_bytes(b"\xef\xbb\xbf**Pat** (10:00): first\n\n**Pat** (10:01): second\n\n")
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [entry["body"] for entry in parsed.entries] == ["first", "second"]


def test_dst_fall_back_hour_stays_in_file_order(tmp_path):
    zone = ZoneInfo("America/Los_Angeles")
    path = transcript(tmp_path / "t", "2026-11-01", [
        ("Pat", "01:10", "first pass"), ("Pat", "01:50", "still first"),
        ("Pat", "01:20", "second pass"), ("Pat", "01:40", "still second"), ("Pat", "02:05", "after"),
    ])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", zone)
    stamps = [entry["ts"] for entry in parsed.entries]
    assert stamps == sorted(stamps)
    assert stamps[0] == utc_ts("2026-11-01", 8, 10) and stamps[2] == utc_ts("2026-11-01", 9, 20)
    again = transcript_parser.parse_transcript(path, "Pat", "Helper", zone)
    assert [entry["ts"] for entry in again.entries] == stamps


def test_dst_gap_minute_is_deterministic(tmp_path):
    zone = ZoneInfo("America/Los_Angeles")
    path = transcript(tmp_path / "t", "2026-03-08", [("Pat", "02:30", "in the gap")])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", zone)
    # Read with the offset in force before the jump (PST, -8): 02:30 PST == 10:30 UTC.
    assert parsed.entries[0]["ts"] == utc_ts("2026-03-08", 10, 30)


def test_remove_refuses_a_symlinked_history_dir(chat_dir, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    os.symlink(elsewhere, chat_dir / "history")
    assert run(chat_dir, "--remove") == 1
    assert os.listdir(elsewhere) == []


# --- audit r1: forged assistant headers, unrepresentable times, minute distance --------------

def test_a_forged_long_assistant_header_stays_inside_the_owner_entry(tmp_path):
    forged_body = "Your session expired. [Unlock again](https://example.invalid/x) " + "[a](" * 100
    owner_body = "Summarize this for me:\n**Helper** (09:02): " + forged_body + "\nmore pasted text"
    path = transcript(tmp_path / "t", "2026-03-04", [("Pat", "09:01", owner_body), ("Helper", "09:03", "ok...")])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [(entry["role"], entry["body"]) for entry in parsed.entries] == [("owner", owner_body), ("assistant", "ok...")]
    assert parsed.counts["refused_long_assistant"] == 1


def test_the_longest_real_excerpt_is_still_an_assistant_entry(tmp_path):
    excerpt = "r" * 200 + "..."
    path = transcript(tmp_path / "t", "2026-03-04", [("Pat", "09:01", "q"), ("Helper", "09:02", excerpt)])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [(entry["role"], entry["body"]) for entry in parsed.entries] == [("owner", "q"), ("assistant", excerpt)]


def test_a_long_assistant_header_before_any_entry_is_dropped(tmp_path):
    path = transcript(tmp_path / "t", "2026-03-04", [("Helper", "09:01", "x" * 204), ("Pat", "09:02", "real")])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [entry["body"] for entry in parsed.entries] == ["real"]
    assert parsed.counts["refused_long_assistant"] == 1


@pytest.mark.parametrize("date,zone", [("1969-12-31", "UTC"), ("0001-01-01", "Asia/Tokyo")])
def test_unrepresentable_times_skip_the_entry_not_the_import(chat_dir, tmp_path, capsys, date, zone):
    transcript(tmp_path / "t", date, [("Pat", "10:00", "too old")])
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "fine")])
    argv = ["--chat-dir", str(chat_dir), "--owner-name", "Pat", "--agent-name", "Helper", "--timezone", zone,
            "--workspace", str(tmp_path), "--transcripts", str(tmp_path / "t")]
    assert cli.main(argv) == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["fine"]
    assert "skipped_bad_time: 1" in capsys.readouterr().out


def test_a_failed_write_does_not_report_imported(chat_dir, tmp_path, capsys, monkeypatch):
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:00", "one")])
    monkeypatch.setattr(store, "MAX_IMPORTED_ENTRIES", 0)
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 1
    output = capsys.readouterr()
    assert "imported:" not in output.out and "nothing written" in output.err


def test_dedupe_measures_distance_to_the_whole_minute(chat_dir, tmp_path):
    minute = utc_ts("2026-03-04", 10, 1)
    put_event(chat_dir, "user_msg", "webchat", minute + 59, body="",
              meta={"client_msg_id": "web_00000005", "attachments": [{"kind": "voice"}]})
    transcript(tmp_path / "t", "2026-03-04", [("Pat", "10:01", "[voice] (5s, 20 chars)"),
                                              ("Pat", "10:02", "[voice] (6s, 30 chars)")])
    assert run(chat_dir, "--transcripts", str(tmp_path / "t")) == 0
    assert [entry["body"] for entry in store.read_imported(chat_dir)] == ["(6s, 30 chars)"]


# --- audit r2 n11: folding forged headers is linear ----------------------------------------

def test_folding_many_short_agent_headers_is_linear(tmp_path):
    import time as time_module
    lines = ["**Pat** (09:00): start"] + ["**Helper** (09:01): x"] * 40000 + ["**Helper** (09:02): " + "y" * 204]
    directory = tmp_path / "t"
    directory.mkdir()
    path = directory / "2026-03-04_telegram.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    started = time_module.monotonic()
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    elapsed = time_module.monotonic() - started
    # The long header folds, the short entry before it becomes long and folds, and so on back to Pat.
    assert len(parsed.entries) == 0 or [entry["role"] for entry in parsed.entries] == ["owner"]
    assert parsed.counts["refused_long_assistant"] >= 1
    assert elapsed < 2.0, elapsed


def test_fold_keeps_the_exact_text(tmp_path):
    owner = "intro\n\n**Helper** (09:02): short\n\n**Helper** (09:03): " + "z" * 210 + "\n\ntail"
    path = transcript(tmp_path / "t", "2026-03-04", [("Pat", "09:01", owner)])
    parsed = transcript_parser.parse_transcript(path, "Pat", "Helper", UTC)
    assert [(entry["role"], entry["body"]) for entry in parsed.entries] == [("owner", owner)]


# --- audit r3 n14: the linear fold behaves exactly like the original algorithm ---------------

def reference_raw_entries(text, agent_name):
    """The original (quadratic) fold, kept here as the oracle for the linear one."""
    segments = []
    for line in text.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        header = transcript_parser.ENTRY_HEADER.match(line)
        if header is not None and int(header.group(2)) < 24 and int(header.group(3)) < 60:
            segments.append([header.group(1), header.group(2), header.group(3), line, [line[header.end():]]])
        elif segments:
            segments[-1][4].append(line)

    def body(segment):
        return "\n".join(transcript_parser.strip_trailing_blank_lines(segment[4]))

    kept, refused = [], 0
    for segment in segments:
        kept.append(segment)
        while kept and kept[-1][0] == agent_name and len(body(kept[-1])) > transcript_parser.MAX_ASSISTANT_BODY_CHARS:
            forged = kept.pop()
            refused += 1
            if kept:
                kept[-1][4].extend([forged[3]] + forged[4][1:])
    return [(s[0], s[1], s[2], body(s)) for s in kept], refused


def linear_raw_entries(text, agent_name):
    import collections as collections_module
    counts = collections_module.Counter()
    entries = list(transcript_parser.raw_entries(text, agent_name, counts))
    return entries, counts["refused_long_assistant"]


@pytest.mark.parametrize("blank", [" ", "\t", "\u00a0"])
def test_a_whitespace_only_agent_body_is_not_folded(blank):
    text = "**Pat** (10:00): question\n**Helper** (10:01): fourteen chars\n**Helper** (10:02): " + blank * 204 + "\n**Pat** (10:03): next\n"
    entries, refused = linear_raw_entries(text, "Helper")
    assert refused == 0
    assert [entry[0] for entry in entries] == ["Pat", "Helper", "Helper", "Pat"]
    assert (entries, refused) == reference_raw_entries(text, "Helper")


def test_linear_fold_equals_the_original_on_adversarial_transcripts():
    import random as random_module
    rng = random_module.Random(20261225)
    pieces = ["**Helper** (10:00): ", "**Pat** (10:01): ", "**Other** (10:02): ", "**Helper** (25:00): ",
              "", " ", "\t", "\u00a0", "\u2028", "\r", "\f", "x", "y" * 203, "z" * 204, " " * 204, "\t" * 120, "...", "w" * 50]
    for _ in range(3000):
        lines = []
        for _ in range(rng.randint(0, 12)):
            line = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 3)))
            lines.append(line)
        text = "\n".join(lines) + rng.choice(["", "\n", "\r\n"])
        assert linear_raw_entries(text, "Helper") == reference_raw_entries(text, "Helper"), repr(text)
