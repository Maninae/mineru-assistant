"""The one place machine- or web-originated text is made safe to show to a reader or an agent.

Python 3.9 compatible (see config.py).

Any string that came from the machine (file names, process names, plist values, hook
commands, log lines) or the web may have been written by an attacker to look like an
instruction or a Markdown heading. Before it is rendered or printed it goes through
`clean_untrusted`:
  - control characters, line/paragraph separators, and bidi/zero-width marks are removed
    (newlines become spaces, so the text can never start a new line);
  - whitespace runs collapse to one space; backticks become `'` (so it cannot close a code span);
  - it is capped at a length, with a short hash suffix so two long values stay distinguishable.
`inline_code` wraps the cleaned text in a code span, which is how every untrusted value
appears in the Markdown report. Finding ids use a fixed alphabet (SAFE_FINDING_ID).
"""

import hashlib
import re

UNTRUSTED_TEXT_MAX_CHARS = 300
TRUNCATION_HASH_CHARS = 8
SAFE_FINDING_ID = re.compile(r"^[a-z]-[0-9a-f]{12}$")
# C0/C1 controls, line/paragraph separators, bidi overrides/isolates, zero-width marks, BOM.
INVISIBLE_OR_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\u200b-\u200f\ufeff]")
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
    cleaned = WHITESPACE_RUN.sub(" ", INVISIBLE_OR_CONTROL.sub(" ", raw)).strip().replace("`", "'")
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


def is_safe_finding_id(text: str) -> bool:
    """True when text is a well-formed finding id (what the CLI accepts as an argument)."""
    return bool(SAFE_FINDING_ID.match(text or ""))
