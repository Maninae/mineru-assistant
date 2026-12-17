"""FAQ section parsing.

Python 3.9 compatible (see config.py).

- "## Proposed by the agent (unconfirmed)": the review agent appends hints here; an
  unconfirmed note is a hint for the owner, never grounds for downgrading a finding.
- The owner's own explanations are NOT kept in the FAQ: each raw report renders
  "Owner-approved items and notes" from approvals.log (written only by init/approve).
"""

PROPOSED_HEADING = "## Proposed by the agent (unconfirmed)"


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
