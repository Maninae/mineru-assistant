"""Security scan R10: approve notes use only letters, digits, spaces, '.', ',', '-'; the template shows the
approve command with the note in single quotes and tells the agent to compose notes from that set."""

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
REPO = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import __main__ as cli  # noqa: E402
from security_scan.untrusted_text import is_safe_note  # noqa: E402


@pytest.mark.parametrize("note", ["mine; rm -rf ~", "it's mine", "$(id)", "`id`", "a\nb", "ok!", "x" * 301, "", "   "])
def test_unsafe_notes_are_rejected_before_anything_is_read(note, tmp_path, monkeypatch):
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "ws"))
    assert not is_safe_note(note)
    assert cli.main(["approve", "--id", "a-0123456789ab", "--note", note]) == 2


@pytest.mark.parametrize("note", ["my own hook, installed 2026-12-16", "Homebrew upgrade. Expected", "ok"])
def test_plain_notes_are_accepted(note):
    assert is_safe_note(note)


def test_template_quotes_the_note_and_states_the_character_set():
    template = (REPO / "engine" / "recurring" / "security-scan.md.template").read_text()
    assert "--note '<why>'" in template and '--note "<why>"' not in template
    assert "letters, digits, spaces" in template
