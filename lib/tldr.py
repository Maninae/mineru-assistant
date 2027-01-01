"""Shared title + TLDR extraction for Mineru markdown briefs.

Single source of truth for the two callers that pull a display summary out of
a brief:

- `extract_tldr_line`: the delivery/CLI path (scripts/deliver-output.py). Returns
  the first heading (or the first non-empty line) as a fallback so the inject-queue
  pointer and Telegram card always have SOMETHING to show.
- `extract_title_and_tldr`: the web/UI path (app/feeds.py). Returns `(title, tldr)`
  where `tldr` is intentionally empty when it would repeat the title, so the Inbox
  card can hide the redundant row.

Both skip a leading YAML frontmatter block, strip markdown decoration, collapse
whitespace, and truncate to `TLDR_MAX_CHARS`. When hunting for the fallback
title (first heading / first non-empty line), both ALSO skip leading blockquote
lines (`> ...`) and status-sentinel lines (`⬜ UNANSWERED` / `✅ ANSWERED`
markers) — the daily-curiosity brief carries its answer-status as a top-of-file
`> **⬜ UNANSWERED**` blockquote, and without that skip the extractor picks up
"⬜ UNANSWERED**" as the title instead of the real question one blank line
below. Explicit `TLDR:` lines are NOT skipped even when blockquoted (`> TLDR:`
is a common producer shape).

Briefs written for Telegram often have no heading and open with a long sentence.
The web path splits that sentence into a short title and a caption
(`split_opening_line`); a heading, or a first line of `OPENING_TITLE_MAX_CHARS`
or less, is always used whole. The delivery path never splits.

The `TL;?DR` regex demands an explicit `:` / `-` separator so prose like
`TLDRs are great` or `TLDR-worthy` cannot hijack the extraction; both `TLDR:`
and the canonical `TL;DR:` spelling match, with optional bold decoration and
quote/list markers.

Python 3.9-compatible (system /usr/bin/python3). Stdlib only.
"""

import re
from typing import List, Tuple


TLDR_MAX_CHARS = 200

# A heading-less first line longer than this is split into title + caption.
OPENING_TITLE_MAX_CHARS = 60
# Shorter leads ("FYI: ...") say too little to stand alone as a title.
OPENING_TITLE_MIN_CHARS = 5

# Where a long opening line may be cut: after a label (`Auth watch: ...`), at a spaced
# dash, or at a sentence end. Two lowercase letters or digits must precede a full stop
# and a non-lowercase character must follow, so "e.g. this" and "v2. x" stay whole.
OPENING_BREAK_RE = re.compile(r":\s+|\s+[\u2013\u2014-]\s+|(?:(?<=[a-z0-9]{2})\.|[!?])\s+(?=[^a-z\s])")
MONTH_ABBREVIATION_RE = re.compile(r"\b(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec|Mr|Mrs|Ms|Dr|St|vs|No)$")

# Tolerates `> **TLDR:**`, `- TLDR:`, `TLDR - `, `TL;DR:`, `**TLDR**: ` etc.
# The `[:\-]\**\s+` tail is load-bearing: it forces a real separator between
# the TLDR marker and the summary text, so words starting with "TLDR" cannot
# swallow the extraction.
TLDR_LINE_RE = re.compile(
    r"^[>\s*-]*\s*TL;?DR\s*\**\s*[:\-]\**\s+(.+)$",
    re.IGNORECASE,
)

# The curiosity brief's `> **⬜ UNANSWERED**` / `> **✅ ANSWERED** · saved to ...`
# status-line pattern. Matches the box glyph + optional bold decoration + the
# ANSWERED/UNANSWERED word anywhere in the line, so the extractor can skip it
# even when authors drop the surrounding blockquote wrapper.
STATUS_SENTINEL_RE = re.compile(r"[⬜✅]\s*\**\s*(UN)?ANSWERED", re.IGNORECASE)


def strip_yaml_frontmatter(lines: List[str]) -> List[str]:
    """Return `lines` with a leading `--- ... ---` block dropped, if present."""
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return lines[i + 1:]
    return lines


def is_title_skip_line(stripped_line: str) -> bool:
    """True when a leading line must NOT become the fallback title/first-line.

    Two kinds of lines are skipped:
      - Blockquote lines (`> ...`): usually meta / status / attribution, not
        the brief's real headline. Callers that want the TLDR out of a
        blockquoted `> TLDR:` still match earlier via TLDR_LINE_RE.
      - Status sentinels (`⬜ UNANSWERED` / `✅ ANSWERED` and their bolded
        variants), whether or not they sit inside a blockquote.
    """
    if stripped_line.startswith(">"):
        return True
    if STATUS_SENTINEL_RE.search(stripped_line):
        return True
    return False


def truncate_display_line(line: str) -> str:
    """Cap a display line at `TLDR_MAX_CHARS`, ending in an ellipsis when cut."""
    if len(line) > TLDR_MAX_CHARS:
        return line[:TLDR_MAX_CHARS - 1].rstrip() + "…"
    return line


def clean_display_line(line: str) -> str:
    """Strip markdown decoration, collapse whitespace, truncate."""
    return truncate_display_line(strip_display_markdown(line))


def strip_display_markdown(line: str) -> str:
    """Strip markdown decoration and collapse whitespace, keeping the full length.

    Runs the paired-emphasis replacements first (`**bold**` → `bold`,
    `__bold__` → `bold`) so the readable text survives, then wipes any
    residual emphasis markers left over — an unpaired trailing `**` (e.g.
    `⬜ UNANSWERED**` after the leading-strip ate the opening pair), a bare
    single `*` italic marker, and inline backticks. Inline emoji are preserved.
    """
    line = re.sub(r"^[#>\s*-]+", "", line)          # heading/quote/list markers
    line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)    # bold pairs
    line = re.sub(r"__(.+?)__", r"\1", line)        # bold-underscore pairs
    line = re.sub(r"\*+", "", line)                 # residual asterisks (unpaired **, single *)
    line = re.sub(r"__+", "", line)                 # residual double-underscore runs
    line = re.sub(r"`+", "", line)                  # inline-code backticks
    return " ".join(line.split())


def split_opening_line(line: str) -> Tuple[str, str]:
    """Split a brief's first line into `(title, caption)` for display.

    - Headings and short lines come back whole with an empty caption.
    - A long line is cut at its first usable break (`OPENING_BREAK_RE`).
    - With no usable break, the title is the first words plus an ellipsis and the
      caption is the whole line, so nothing is lost.
    """
    text = strip_display_markdown(line)
    if line.lstrip().startswith("#") or len(text) <= OPENING_TITLE_MAX_CHARS:
        return truncate_display_line(text), ""
    for match in OPENING_BREAK_RE.finditer(text):
        lead = text[:match.start()].rstrip()
        if len(lead) > OPENING_TITLE_MAX_CHARS:
            break
        if len(lead) < OPENING_TITLE_MIN_CHARS or MONTH_ABBREVIATION_RE.search(lead):
            continue
        closing_mark = match.group().strip()
        title = lead + closing_mark if closing_mark in ("!", "?") else lead
        return title, truncate_display_line(text[match.end():])
    shortened = text[:OPENING_TITLE_MAX_CHARS].rsplit(" ", 1)[0].rstrip(" ,;")
    return shortened + "…", truncate_display_line(text)


def extract_tldr_line(content: str) -> str:
    """Pull a one-line TLDR from brief markdown.

    Preference order:
      1. An explicit `TLDR:` line (case-insensitive, tolerates `**TLDR:**` /
         list markers / the `TL;DR` spelling). Blockquoted `> TLDR:` matches too.
      2. The first markdown heading (skipping blockquote / status-sentinel lines).
      3. The first non-empty non-skip line.
    """
    lines = strip_yaml_frontmatter(content.splitlines())
    first_heading = ""
    first_nonempty = ""
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        tldr_match = TLDR_LINE_RE.match(stripped)
        if tldr_match:
            return clean_display_line(tldr_match.group(1))
        if is_title_skip_line(stripped):
            continue
        if not first_heading and stripped.startswith("#"):
            first_heading = stripped
        if not first_nonempty:
            first_nonempty = stripped
    return clean_display_line(first_heading or first_nonempty)


def extract_title_and_tldr(content: str) -> Tuple[str, str]:
    """Web-facing wrapper: `(title, tldr)` for an Inbox card.

    - title: first `# heading`, else first non-empty non-skip line. A `##` or
      deeper heading counts only when it opens the brief; further down it names
      a section
      (blockquote / status-sentinel lines are ignored — see
      `is_title_skip_line`). A long first line is shortened by
      `split_opening_line`.
    - tldr:  an explicit `TLDR:` line, else the caption split off a long first
      line, else an empty string, never a repeat of the title. The web UI hides the tldr row in that case, so
      Inbox cards no longer show the same string twice.
    """
    lines = strip_yaml_frontmatter(content.splitlines())
    first_heading = ""
    first_nonempty = ""
    explicit_tldr = ""
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        tldr_match = TLDR_LINE_RE.match(stripped)
        if tldr_match and not explicit_tldr:
            explicit_tldr = clean_display_line(tldr_match.group(1))
        if is_title_skip_line(stripped):
            continue
        is_title_heading = stripped.startswith("# ") or (stripped.startswith("#") and not first_nonempty)
        if not first_heading and is_title_heading:
            first_heading = stripped
        if not first_nonempty:
            first_nonempty = stripped
    opening_line = first_heading or first_nonempty
    title, caption = split_opening_line(opening_line)
    tldr = explicit_tldr or caption
    return title, "" if tldr == title else tldr
