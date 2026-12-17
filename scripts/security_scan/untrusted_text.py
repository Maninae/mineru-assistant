"""The one place machine- or web-originated text is made safe to show to a reader or an agent.

Python 3.9 compatible (see config.py).

Any string that came from the machine (file names, process names, plist values, hook
commands, log lines) or the web may have been written by an attacker to look like an
instruction or a Markdown heading. Before it is rendered or printed it goes through
`clean_untrusted`:
  - control characters and line/paragraph separators become spaces (so the text can never
    start a new line); every Unicode format character (category Cf: bidi controls, zero-width
    marks, tag characters, soft hyphen) and other invisible marks are removed;
  - whitespace runs collapse to one space; backticks and look-alikes become `'` (so the text
    cannot close a code span);
  - it is capped at a length, with a short hash suffix so two long values stay distinguishable.
`inline_code` wraps the cleaned text in a code span, which is how every untrusted value
appears in the Markdown report. Finding ids use a fixed alphabet (SAFE_FINDING_ID).
"""

import hashlib
import re
import unicodedata

UNTRUSTED_TEXT_MAX_CHARS = 300
TRUNCATION_HASH_CHARS = 8
SAFE_FINDING_ID = re.compile(r"[a-z]-[0-9a-f]{12}")
SAFE_NOTE = re.compile(r"[A-Za-z0-9 .,-]{1,300}")
# C0/C1 controls and line/paragraph separators become spaces (they could start a new line).
LINE_BREAKING_OR_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u0085]")
# Invisible characters that are not category Cf: variation selectors, combining grapheme
# joiner, Hangul fillers, Khmer inherent vowels. Removed outright.
OTHER_INVISIBLE = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0\ufe00-\ufe0f\U000e0100-\U000e01ef]")
# Characters that render like a backtick and could close a code span in some renderers.
BACKTICK_LOOKALIKES = re.compile("[`\uff40\u02cb\u2035\u0060]")
WHITESPACE_RUN = re.compile(r"\s+")


def clean_untrusted(text: object, limit: int = UNTRUSTED_TEXT_MAX_CHARS) -> str:
    """Single-line, backtick-free, length-capped form of any value.

    Args:
        text: anything (non-strings are str()-ed).
        limit: maximum characters kept before the truncation suffix.
    Returns:
        The cleaned text; truncated values end with "...#<8 hex of the full value>".
    """
    raw = text if isinstance(text, str) else str(text)
    without_format = "".join(character for character in LINE_BREAKING_OR_CONTROL.sub(" ", raw)
                             if unicodedata.category(character) != "Cf")
    cleaned = WHITESPACE_RUN.sub(" ", OTHER_INVISIBLE.sub("", without_format)).strip()
    cleaned = BACKTICK_LOOKALIKES.sub("'", cleaned)
    if len(cleaned) <= limit:
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:TRUNCATION_HASH_CHARS]
    return "%s...#%s" % (cleaned[:limit], digest)


def inline_code(text: object, limit: int = UNTRUSTED_TEXT_MAX_CHARS) -> str:
    """The cleaned value inside a Markdown code span."""
    return "`%s`" % clean_untrusted(text, limit)


def table_cell(text: object, limit: int = UNTRUSTED_TEXT_MAX_CHARS) -> str:
    """A code span safe inside a Markdown table cell (pipes would split the cell)."""
    return inline_code(clean_untrusted(text, limit).replace("|", "\u00a6"), limit + 20)


def is_safe_note(text: str) -> bool:
    """True when an approve note uses only letters, digits, spaces, '.', ',', '-' (and is 1-300 chars).

    The note is shown back to the owner inside a shell command and stored in the log, so it
    can carry no quote, `$`, backtick, `;`, or newline.
    """
    return bool(SAFE_NOTE.fullmatch(text or "")) and bool((text or "").strip())


def is_safe_finding_id(text: str) -> bool:
    """True when text is a well-formed finding id (what the CLI accepts as an argument)."""
    return bool(SAFE_FINDING_ID.fullmatch(text or ""))
