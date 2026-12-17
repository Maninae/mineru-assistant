"""Security scan R11: every Unicode format (Cf) character and other invisible or bidi marks are stripped;
look-alike backticks are neutralized; a finding id with a trailing newline is rejected."""

import sys
import unicodedata
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.untrusted_text import clean_untrusted, inline_code, is_safe_finding_id  # noqa: E402

INVISIBLES = ["\u2060", "\u061c", "\u180e", "\ufe0f", "\U000e0041\U000e0042", "\u3164", "\u115f", "\u00ad", "\u2061",
              "\u034f", "\U000e0100", "\u200b", "\u202e", "\u2066", "\ufeff", "\u17b4"]


@pytest.mark.parametrize("mark", INVISIBLES, ids=lambda mark: "U+%04X" % ord(mark[0]))
def test_invisible_marks_are_removed(mark):
    assert clean_untrusted("a%sb" % mark) == "ab"


def test_no_format_character_survives_anywhere_in_the_bmp_or_tag_block():
    sample = "".join(chr(code) for code in list(range(0x80, 0x3000)) + list(range(0xE0000, 0xE0080))
                     if unicodedata.category(chr(code)) == "Cf")
    assert not any(unicodedata.category(character) == "Cf" for character in clean_untrusted(sample, 100000))


def test_lookalike_backticks_cannot_close_a_code_span():
    assert "`" not in inline_code("a\uff40b\u02cbc")[1:-1] and "\uff40" not in clean_untrusted("a\uff40b")


def test_finding_id_with_trailing_newline_is_rejected():
    assert is_safe_finding_id("a-0123456789ab") and not is_safe_finding_id("a-0123456789ab\n")
