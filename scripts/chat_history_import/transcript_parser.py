"""Parse one Telegram transcript file into history entries.

The daemon's `log_conversation` appends, per turn, `**<Name>** (HH:MM): <text>\\n\\n` under a short
preamble. Rules:
  - The file name must be `YYYY-MM-DD_telegram.md`; it gives the date.
  - An entry starts at a line matching ENTRY_HEADER; its body runs to the next header line, with
    trailing blank lines stripped and nothing else changed (lines split on `\\n` only).
  - Names other than the owner/agent names are skipped (counted).
  - Owner bodies starting with a MEDIA_PREFIXES key set `media_kind`; the rest of the text is kept
    verbatim as the body. Assistant bodies ending `...` (the daemon's 200-character excerpt) set
    `excerpt` and keep the `...`.
  - `ts` = the local date + HH:MM in the given zone, plus 0.001 x the entry's index among all
    headers of that minute in file order. `hid` from `lib.chat_history_store.make_hid`.
  - Bodies over the store's 64 KiB limit are skipped (counted), never cut.

Python 3.9, stdlib only.
"""

import collections
import datetime
import re
from pathlib import Path
from typing import Dict, List, Optional

from lib import chat_history_store

TRANSCRIPT_NAME_PATTERN = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})_telegram\.md")
ENTRY_HEADER = re.compile(r"\*\*([^*\n]{1,200})\*\* \(([0-9]{2}):([0-9]{2})\): ")
# The prefixes the daemon's media handlers write before the logged text (an archive is a document).
MEDIA_PREFIXES = (
    ("[photo] ", "photo"),
    ("[voice] ", "voice"),
    ("[document] ", "document"),
    ("[archive] ", "document"),
    ("[video] ", "video"),
)
EXCERPT_SUFFIX = "..."
MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024
INDEX_TS_STEP = 0.001


class TranscriptRefused(Exception):
    """The file cannot be imported (bad name, unreadable, too large)."""


class ParsedTranscript:
    """One file's entries (store records) and its counts."""

    def __init__(self, source_date: str) -> None:
        self.source_date = source_date
        self.header_count = 0
        self.entries: List[Dict] = []
        self.counts: "collections.Counter" = collections.Counter()


def transcript_date(path: Path) -> str:
    """The `YYYY-MM-DD` of a well-named transcript, else TranscriptRefused."""
    match = TRANSCRIPT_NAME_PATTERN.fullmatch(path.name)
    if match is None:
        raise TranscriptRefused("name")
    try:
        datetime.date.fromisoformat(match.group(1))
    except ValueError:
        raise TranscriptRefused("date")
    return match.group(1)


def read_transcript_text(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_TRANSCRIPT_BYTES + 1)
    except OSError:
        raise TranscriptRefused("unreadable")
    if len(raw) > MAX_TRANSCRIPT_BYTES:
        raise TranscriptRefused("too_large")
    return raw.decode("utf-8", "replace")


def split_media_prefix(body: str):
    """(media_kind, rest) for an owner body; (None, body) without a known prefix."""
    for prefix, kind in MEDIA_PREFIXES:
        if body.startswith(prefix):
            return kind, body[len(prefix):]
    return None, body


def strip_trailing_blank_lines(lines: List[str]) -> List[str]:
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    return lines[:end]


def local_timestamp(source_date: str, hour: int, minute: int, zone: datetime.tzinfo) -> float:
    day = datetime.date.fromisoformat(source_date)
    return datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).timestamp()


def raw_entries(text: str):
    """(name, HH, MM, body) per header, in file order."""
    current = None
    for line in text.split("\n"):
        header = ENTRY_HEADER.match(line)
        if header is not None and int(header.group(2)) < 24 and int(header.group(3)) < 60:
            if current is not None:
                yield current[0], current[1], current[2], "\n".join(strip_trailing_blank_lines(current[3]))
            current = (header.group(1), header.group(2), header.group(3), [line[header.end():]])
        elif current is not None:
            current[3].append(line)
    if current is not None:
        yield current[0], current[1], current[2], "\n".join(strip_trailing_blank_lines(current[3]))


def parse_transcript(path: Path, owner_name: str, agent_name: str, zone: datetime.tzinfo,
                     before_ts: Optional[float] = None) -> ParsedTranscript:
    """Entries of one transcript (rules in the module docstring); raises TranscriptRefused."""
    parsed = ParsedTranscript(transcript_date(path))
    per_minute = collections.Counter()
    for name, hh, mm, body in raw_entries(read_transcript_text(path)):
        parsed.header_count += 1
        hhmm = "%s:%s" % (hh, mm)
        index_in_minute = per_minute[hhmm]
        per_minute[hhmm] += 1
        if name == owner_name:
            role = "owner"
            media_kind, body = split_media_prefix(body)
        elif name == agent_name:
            role, media_kind = "assistant", None
        else:
            parsed.counts["skipped_unknown_name"] += 1
            continue
        if not chat_history_store.body_fits(body):
            parsed.counts["skipped_too_long"] += 1
            continue
        ts = round(local_timestamp(parsed.source_date, int(hh), int(mm), zone) + INDEX_TS_STEP * index_in_minute, 3)
        if before_ts is not None and ts >= before_ts:
            parsed.counts["skipped_after_cutoff"] += 1
            continue
        parsed.entries.append({
            "v": chat_history_store.ENTRY_VERSION,
            "hid": chat_history_store.make_hid(parsed.source_date, hhmm, index_in_minute, role, body),
            "ts": ts,
            "role": role,
            "body": body,
            "excerpt": role == "assistant" and body.endswith(EXCERPT_SUFFIX),
            "media_kind": media_kind,
            "source_date": parsed.source_date,
        })
    return parsed
