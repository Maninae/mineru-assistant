"""The FAQ's two machine-specific sections and the one writer of the owner-confirmed one.

Python 3.9 compatible (see config.py).

- "## Owner-confirmed notes": written ONLY by `approve --note` (append_owner_note); the
  agent never edits it, and the post-run guard checks it is byte-identical.
- "## Proposed by the agent (unconfirmed)": the review agent appends hints here; an
  unconfirmed note is a hint for the owner, never grounds for downgrading a finding.
"""

from pathlib import Path
from typing import List

from security_scan.untrusted_text import clean_untrusted

CONFIRMED_HEADING = "## Owner-confirmed notes"
PROPOSED_HEADING = "## Proposed by the agent (unconfirmed)"
OWNER_NOTE_MAX_CHARS = 500


def section_bounds(text: str, heading: str):
    """(start, end) character offsets of a `## ` section's body, or None when absent."""
    lines = text.splitlines(keepends=True)
    offset = 0
    start = None
    for line in lines:
        if start is None and line.rstrip("\n") == heading:
            start = offset + len(line)
        elif start is not None and line.startswith("## "):
            return start, offset
        offset += len(line)
    return (start, len(text)) if start is not None else None


def section_text(text: str, heading: str) -> str:
    """Body of one `## ` section ("" when absent)."""
    bounds = section_bounds(text, heading)
    return text[bounds[0]:bounds[1]] if bounds else ""


def append_owner_note(faq_path: Path, date: str, finding_ids: List[str], note: str) -> None:
    """Append one owner note (single line, sanitized) at the end of the confirmed section.

    Creates the section at the end of the file when it is missing.
    """
    text = faq_path.read_text(encoding="utf-8") if faq_path.exists() else ""
    line = "- %s, approved %s: %s\n" % (date, ", ".join(finding_ids), clean_untrusted(note, OWNER_NOTE_MAX_CHARS))
    bounds = section_bounds(text, CONFIRMED_HEADING)
    if bounds is None:
        text = text.rstrip("\n") + "\n\n%s\n\n%s" % (CONFIRMED_HEADING, line)
    else:
        body = text[bounds[0]:bounds[1]].rstrip("\n")
        text = text[:bounds[0]] + body + ("\n" if body else "") + line + "\n" + text[bounds[1]:].lstrip("\n")
    faq_path.write_text(text, encoding="utf-8")
