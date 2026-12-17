"""FAQ section parsing.

Python 3.9 compatible (see config.py).

- "## Proposed by the agent (unconfirmed)": the review agent appends hints here; an
  unconfirmed note is a hint for the owner, never grounds for downgrading a finding.
- "## Resolved on this Mac (owner-confirmed in session)": written only by the interactive main
  session on the owner's word. The agent-write guard keeps it byte-identical and in place and
  refuses any heading that could be mistaken for it (`resolved_section_problem`).
- Approvals that silence a finding are NOT kept in the FAQ: each raw report renders
  "Owner-approved items and notes" from approvals.log (written only by init/approve).
"""

import re
import unicodedata
from typing import List, Optional

PROPOSED_HEADING = "## Proposed by the agent (unconfirmed)"
RESOLVED_HEADING = "## Resolved on this Mac (owner-confirmed in session)"
# Any heading whose normalized text starts with this is the owner section or a look-alike of it.
RESOLVED_HEADING_KEY_PREFIX = "resolved on this mac"
HEADING_LINE = re.compile(r"^\s{0,3}#{1,6}")
WHITESPACE_RUN = re.compile(r"\s+")


def heading_key(line: str) -> Optional[str]:
    """Normalized text of a Markdown heading line (None when the line is not a heading).

    NFKC folds full-width letters, Cf characters (zero-width and direction marks) are dropped,
    whitespace runs collapse, and case is folded, so look-alike spellings compare equal.
    """
    normalized = "".join(character for character in unicodedata.normalize("NFKC", line)
                         if unicodedata.category(character) != "Cf")
    match = HEADING_LINE.match(normalized)
    if match is None:
        return None
    return WHITESPACE_RUN.sub(" ", normalized[match.end():]).strip().casefold()


def resolved_section(text: str) -> Optional[str]:
    """The owner section from its exact heading line to the next `## ` heading or end of file."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip("\n") == RESOLVED_HEADING:
            end = next((later for later in range(index + 1, len(lines)) if lines[later].startswith("## ")), len(lines))
            return "".join(lines[index:end])
    return None


def look_alike_heading_count(text: str) -> int:
    """Heading lines (any level) that are, or could be mistaken for, the owner section's heading."""
    return sum(1 for line in text.splitlines()
               if (heading_key(line) or "").startswith(RESOLVED_HEADING_KEY_PREFIX))


def top_level_headings(text: str) -> List[str]:
    """The `## ` heading lines in order (the section's position among them must not change)."""
    return [line for line in text.splitlines() if line.startswith("## ")]


def resolved_section_problem(before: str, after: str) -> str:
    """Why `after` changed the owner section relative to `before` ("" when it did not).

    - Present before: byte-identical after, same position among the `## ` headings, and no
      extra heading that looks like it.
    - Absent before (an older FAQ): still valid, but no heading that looks like it may appear.
    """
    original = resolved_section(before)
    if original is None:
        return "the agent added an owner-section heading" if look_alike_heading_count(after) else ""
    if resolved_section(after) != original:
        return "the owner-confirmed section was changed or removed"
    if look_alike_heading_count(after) != look_alike_heading_count(before):
        return "a heading that looks like the owner-confirmed section was added"
    if top_level_headings(after) != top_level_headings(before):
        return "the FAQ's sections were renamed, added, or reordered"
    return ""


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
