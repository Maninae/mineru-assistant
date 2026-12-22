"""extract-cc-sessions: incremental extraction of long-running sessions.

Drives the real script in a subprocess against a synthetic HOME / MINERU_HOME, so the
CC project-dir derivation, the state file and the fragment headers are all exercised.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "extract-cc-sessions.py"
SYSTEM_PYTHON_39 = Path("/usr/bin/python3")
SESSION_ID = "aaaaaaaa-1111-2222-3333-444444444444"


class Sandbox:
    """A fake home with one CC project dir, a workspace, and helpers to run the extractor."""

    def __init__(self, root: Path):
        self.home = root / "home"
        self.workspace = self.home / "ws"
        self.workspace.mkdir(parents=True)
        slug = str(self.workspace).replace("/", "-").replace(".", "-")
        self.project_dir = self.home / ".claude" / "projects" / slug
        self.project_dir.mkdir(parents=True)
        self.daily = self.workspace / "memory" / "daily"
        self.state_file = self.workspace / "cache" / "extract-cc-sessions-state.json"
        self.counter = 0

    def transcript(self, session_id: str = SESSION_ID) -> Path:
        return self.project_dir / f"{session_id}.jsonl"

    def append_turns(self, turns, session_id: str = SESSION_ID) -> None:
        """turns: (utc_timestamp, role, text) tuples, appended like CC does."""
        with open(self.transcript(session_id), "a", encoding="utf-8") as f:
            for timestamp, role, text in turns:
                self.counter += 1
                f.write(json.dumps(self.entry(timestamp, role, text, f"u{self.counter}")) + "\n")
                f.write(json.dumps({"type": "system", "timestamp": timestamp}) + "\n")

    @staticmethod
    def entry(timestamp, role, text, uuid):
        """One CC transcript entry with a single text block."""
        return {"type": role, "timestamp": timestamp, "uuid": uuid,
                "message": {"role": role, "content": [{"type": "text", "text": text}]}}

    def run(self, since: str, *extra, python: str = sys.executable) -> str:
        env = dict(os.environ, HOME=str(self.home), MINERU_HOME=str(self.workspace))
        result = subprocess.run([python, str(SCRIPT), "--since", since, *extra],
                                env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return result.stdout + result.stderr

    def fragments(self):
        return sorted(self.daily.glob("*_cc.md")) if self.daily.exists() else []

    def emitted_texts(self):
        """Every conversation line across all fragments, in order (duplicates kept)."""
        lines = []
        for fragment in self.fragments():
            body = fragment.read_text().split("## Conversation", 1)[1]
            lines += [line for line in body.splitlines() if line.startswith(("user: ", "assistant: "))]
        return lines


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


# Day 1 = 2026-01-10 PT (UTC-8). 20:00Z is noon PT; 08:30Z next day is 00:30 PT on day 2.
DAY1_TURNS = [
    ("2026-01-10T20:00:00.000Z", "user", "turn-01"),
    ("2026-01-10T20:00:05.000Z", "assistant", "turn-02"),
    ("2026-01-11T07:50:00.000Z", "user", "turn-03"),  # 23:50 PT day 1
    ("2026-01-11T08:30:00.000Z", "assistant", "turn-04"),  # 00:30 PT day 2
]
DAY2_LATER_TURNS = [
    ("2026-01-11T18:00:00.000Z", "user", "turn-05"),
    ("2026-01-11T18:00:10.000Z", "assistant", "turn-06"),
]


def test_long_session_is_extracted_every_night_without_duplicates(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    first = sandbox.run("2026-01-10")
    names = [f.name for f in sandbox.fragments()]
    assert [n[:10] for n in names] == ["2026-01-10", "2026-01-11"], first
    assert all(n.endswith("_aaaaaaaa_cc.md") for n in names)

    # The daemon keeps the same session open; the next night must pick up the rest of day 2.
    sandbox.append_turns(DAY2_LATER_TURNS)
    second = sandbox.run("2026-01-11")
    assert "already extracted" not in second
    texts = sandbox.emitted_texts()
    assert sorted(texts) == sorted(f"{r}: {t}" for _, r, t in DAY1_TURNS + DAY2_LATER_TURNS)
    assert len(texts) == len(set(texts)), "a turn was written twice"


def test_turns_land_in_the_day_of_their_own_timestamp(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    sandbox.run("2026-01-10")
    day1, day2 = sandbox.fragments()
    assert "turn-03" in day1.read_text() and "turn-04" not in day1.read_text()
    assert "turn-04" in day2.read_text()
    assert "- **Last message**: 2026-01-11T08:30:00.000Z" in day2.read_text()


def test_rerun_is_idempotent(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    sandbox.run("2026-01-10")
    before = [(f.name, f.read_text()) for f in sandbox.fragments()]
    output = sandbox.run("2026-01-10")
    assert "Up to date" in output
    assert [(f.name, f.read_text()) for f in sandbox.fragments()] == before


def test_explicit_older_date_rerun_does_not_duplicate(sandbox):
    sandbox.append_turns(DAY1_TURNS + DAY2_LATER_TURNS)
    sandbox.run("2026-01-11")
    sandbox.run("2026-01-09")
    texts = sandbox.emitted_texts()
    assert len(texts) == len(set(texts))
    # Turns before the first run's window stay out: the mark sits past them.
    assert "user: turn-01" not in texts


def test_window_floor_excludes_earlier_days(sandbox):
    sandbox.append_turns(DAY1_TURNS + DAY2_LATER_TURNS)
    sandbox.run("2026-01-11")
    assert {f.name[:10] for f in sandbox.fragments()} == {"2026-01-11"}
    assert sorted(sandbox.emitted_texts()) == sorted(["assistant: turn-04", "user: turn-05", "assistant: turn-06"])


def test_missing_state_falls_back_to_fragments_on_disk(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    sandbox.run("2026-01-10")
    sandbox.state_file.unlink()
    sandbox.append_turns(DAY2_LATER_TURNS)
    sandbox.run("2026-01-10")
    texts = sandbox.emitted_texts()
    assert len(texts) == len(set(texts)) == 6


def test_corrupt_state_warns_and_falls_back(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    sandbox.run("2026-01-10")
    sandbox.state_file.write_text("{not json")
    output = sandbox.run("2026-01-10")
    assert "unreadable state file" in output
    assert len(sandbox.emitted_texts()) == 4


def test_state_survives_fragments_being_trashed_after_consolidation(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    sandbox.run("2026-01-10")
    for fragment in sandbox.fragments():
        fragment.unlink()  # consolidation trashed them
    sandbox.append_turns(DAY2_LATER_TURNS)
    sandbox.run("2026-01-11")
    assert sorted(sandbox.emitted_texts()) == ["assistant: turn-06", "user: turn-05"]


def test_no_state_and_no_fragments_starts_at_window(sandbox):
    sandbox.append_turns(DAY1_TURNS + DAY2_LATER_TURNS)
    sandbox.run("2026-01-11", "--state-file", str(sandbox.workspace / "elsewhere.json"))
    assert len(sandbox.emitted_texts()) == 3


def test_same_timestamp_turn_written_after_a_run_is_not_lost(sandbox):
    shared = "2026-01-10T20:00:00.000Z"
    sandbox.append_turns([(shared, "user", "tie-a"), (shared, "assistant", "tie-b"), (shared, "user", "tie-c")])
    sandbox.run("2026-01-10")
    sandbox.append_turns([(shared, "assistant", "tie-d")])
    sandbox.run("2026-01-10")
    texts = sandbox.emitted_texts()
    assert sorted(texts) == ["assistant: tie-b", "assistant: tie-d", "user: tie-a", "user: tie-c"]


def test_same_timestamp_ties_across_three_runs_do_not_duplicate(sandbox):
    shared = "2026-01-10T20:00:00.000Z"
    sandbox.append_turns([(shared, "user", "tie-a"), (shared, "assistant", "tie-b")])
    sandbox.append_turns([(shared, "user", "tie-c")])
    sandbox.run("2026-01-10")
    sandbox.append_turns([(shared, "assistant", "tie-d")])
    sandbox.run("2026-01-10")
    sandbox.run("2026-01-10")
    texts = sandbox.emitted_texts()
    assert sorted(texts) == ["assistant: tie-b", "assistant: tie-d", "user: tie-a", "user: tie-c"]


def test_turn_appended_slightly_out_of_order_is_not_lost(sandbox):
    sandbox.append_turns(DAY1_TURNS[:2] + [("2026-01-10T20:10:00.000Z", "user", "turn-later")])
    sandbox.run("2026-01-10")
    # A queued message stamped before the last written turn, appended after the run.
    sandbox.append_turns([("2026-01-10T20:05:00.000Z", "user", "turn-queued")])
    sandbox.run("2026-01-10")
    texts = sandbox.emitted_texts()
    assert texts.count("user: turn-queued") == 1 and len(texts) == 4


def test_turn_without_uuid_is_written_once(sandbox):
    sandbox.append_turns(DAY1_TURNS[:2])
    entry = Sandbox.entry("2026-01-10T20:01:00.000Z", "user", "no-uuid-turn", None)
    del entry["uuid"]
    with open(sandbox.transcript(), "a") as f:
        f.write(json.dumps(entry) + "\n")
    sandbox.run("2026-01-10")
    sandbox.run("2026-01-10")
    assert sandbox.emitted_texts().count("user: no-uuid-turn") == 1


def test_missed_night_is_caught_up_from_the_mark(sandbox):
    sandbox.append_turns(DAY1_TURNS[:3])
    sandbox.run("2026-01-10")
    # The next night's run never happened; these turns are from late day 1 and day 2.
    sandbox.append_turns([("2026-01-11T07:55:00.000Z", "user", "late-day1")] + DAY2_LATER_TURNS)
    sandbox.run("2026-01-12")
    texts = sandbox.emitted_texts()
    assert "user: late-day1" in texts and "user: turn-05" in texts
    assert len(texts) == len(set(texts)) == 6
    assert (sandbox.daily / "2026-01-10_23-55-00_aaaaaaaa_cc.md").exists()


def test_catch_up_is_capped(sandbox):
    sandbox.append_turns(DAY1_TURNS[:3])
    sandbox.run("2026-01-10")
    sandbox.append_turns([("2026-01-12T22:00:00.000Z", "user", "too-old"),
                          ("2026-01-30T20:00:00.000Z", "user", "recent")])
    sandbox.run("2026-01-30")
    texts = sandbox.emitted_texts()
    assert "user: too-old" not in texts and "user: recent" in texts


def test_quoted_header_inside_a_legacy_fragment_is_ignored(sandbox):
    sandbox.append_turns(DAY1_TURNS + DAY2_LATER_TURNS)
    sandbox.daily.mkdir(parents=True)
    (sandbox.daily / "2026-01-11_00-59-00_cc.md").write_text(
        f"# Session: 2026-01-11 (Claude Code)\n\n- **Session ID**: {SESSION_ID}\n\n## Conversation\n\n"
        "- **Last message**: 2026-01-12T00:00:00.000Z\n")
    sandbox.run("2026-01-11")
    assert "user: turn-05" in sandbox.emitted_texts()


def test_rewritten_transcript_resumes_from_timestamp(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    sandbox.run("2026-01-10")
    # A rewrite (e.g. compaction into a shorter file) keeps only the tail, uuids intact, then grows.
    kept_tail = sandbox.transcript().read_text().splitlines(keepends=True)[-2:]
    sandbox.transcript().write_text("".join(kept_tail))
    sandbox.append_turns(DAY2_LATER_TURNS)
    output = sandbox.run("2026-01-10")
    assert "shrank" in output
    texts = sandbox.emitted_texts()
    assert texts.count("assistant: turn-04") == 1
    assert "user: turn-05" in texts and "assistant: turn-06" in texts


def test_legacy_fragment_without_last_message_header_uses_filename_time(sandbox):
    sandbox.append_turns(DAY1_TURNS + DAY2_LATER_TURNS)
    sandbox.daily.mkdir(parents=True)
    # Old-format fragment written at 00:59 PT on day 2, before the header existed.
    (sandbox.daily / "2026-01-11_00-59-00_cc.md").write_text(
        f"# Session: 2026-01-11 (Claude Code)\n\n- **Session ID**: {SESSION_ID}\n- **Source**: claude-code\n"
        "- **Messages**: 4\n\n## Conversation\n\nuser: turn-01\n")
    sandbox.run("2026-01-11")
    new = [f for f in sandbox.fragments() if f.name != "2026-01-11_00-59-00_cc.md"]
    assert len(new) == 1
    assert "turn-04" not in new[0].read_text() and "turn-05" in new[0].read_text()


def test_busy_day_is_split_into_parts_without_dropping_turns(sandbox):
    turns = [(f"2026-01-10T20:{i // 60:02d}:{i % 60:02d}.000Z", "user" if i % 2 == 0 else "assistant", f"m{i:03d}")
             for i in range(250)]
    sandbox.append_turns(turns)
    sandbox.run("2026-01-10")
    fragments = sandbox.fragments()
    assert len(fragments) == 3
    assert "- **Part**: 1 of 3" in fragments[0].read_text()
    texts = sandbox.emitted_texts()
    assert len(texts) == 250 == len(set(texts))


def test_short_interactive_session_is_skipped_and_picked_up_once_it_grows(sandbox):
    sandbox.append_turns(DAY1_TURNS[:2])
    assert "too short" in sandbox.run("2026-01-10")
    assert sandbox.fragments() == []
    sandbox.append_turns(DAY1_TURNS[2:3])
    sandbox.run("2026-01-10")
    assert len(sandbox.emitted_texts()) == 3


def test_dry_run_writes_nothing(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    output = sandbox.run("2026-01-10", "--dry-run")
    assert "Would write" in output
    assert sandbox.fragments() == [] and not sandbox.state_file.exists()


def test_output_dir_and_state_file_overrides(sandbox, tmp_path):
    sandbox.append_turns(DAY1_TURNS)
    out_dir = tmp_path / "scratch-out"
    state = tmp_path / "scratch-state.json"
    sandbox.run("2026-01-10", "--output-dir", str(out_dir), "--state-file", str(state))
    assert len(list(out_dir.glob("*_cc.md"))) == 2 and state.exists()
    assert sandbox.fragments() == [] and not sandbox.state_file.exists()


def test_sidechain_turns_are_ignored(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    side = Sandbox.entry("2026-01-10T21:00:00.000Z", "user", "subagent-brief", "side1")
    side["isSidechain"] = True
    with open(sandbox.transcript(), "a") as f:
        f.write(json.dumps(side) + "\n")
    sandbox.run("2026-01-10")
    assert not any("subagent-brief" in t for t in sandbox.emitted_texts())


@pytest.mark.skipif(not SYSTEM_PYTHON_39.exists() or shutil.which(str(SYSTEM_PYTHON_39)) is None,
                    reason="no system python3 to check older-runtime compatibility")
def test_runs_under_the_system_python(sandbox):
    sandbox.append_turns(DAY1_TURNS)
    sandbox.run("2026-01-10", python=str(SYSTEM_PYTHON_39))
    sandbox.append_turns(DAY2_LATER_TURNS)
    sandbox.run("2026-01-11", python=str(SYSTEM_PYTHON_39))
    texts = sandbox.emitted_texts()
    assert len(texts) == len(set(texts)) == 6
