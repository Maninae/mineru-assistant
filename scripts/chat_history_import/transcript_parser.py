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
  - CRLF line ends parse like LF (one trailing `\r` per line dropped); a leading UTF-8 BOM is ignored.
  - DST: the minute is resolved in the zone deterministically. A minute that does not exist (the
    spring-forward gap) is read with the offset in force before the jump (`fold=0`), so 02:30 in
    a gap that skips to 03:00 lands one hour later in real time. A minute that happens twice (the
    fall-back hour) is the first occurrence until the file's times go backwards inside that hour;
    from then on repeated minutes are the second occurrence, so file order is kept.
  - Forged headers: owner text is logged raw, so a pasted line shaped `**<agent>** (HH:MM): ` would
    start a fake assistant entry. An agent entry longer than MAX_ASSISTANT_BODY_CHARS (203, the
    daemon's own maximum) is therefore not a header: that line and its body stay in the entry
    before it (`refused_long_assistant`). The limit is per forged entry: each forged assistant
    entry is at most 203 characters, but pasted text can still hold several of them.
  - Format limit: any other body line that looks like `**Name** (HH:MM): ` starts a new entry (the
    daemon's format has no escaping). With an unknown name the rest of the real entry is then
    counted as `skipped_unknown_name`.
  - An entry whose time is before 1970 or not representable is skipped (`skipped_bad_time`).

Python 3.9, stdlib only.
"""

import collections
import datetime
import re
from pathlib import Path
from typing import Dict, Iterator, List, Optional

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
# The daemon logs at most the first 200 characters of a reply plus "..." (landline/claude/dispatch.py,
# `snippet = result.streamed_text[:200]` then `+= "..."`), so a longer agent body was never written by it.
MAX_ASSISTANT_BODY_CHARS = 203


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
    # utf-8-sig: a leading BOM must not hide the first header.
    return raw.decode("utf-8-sig", "replace")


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


def local_datetime(source_date: str, hour: int, minute: int, zone: datetime.tzinfo, fold: int = 0) -> datetime.datetime:
    day = datetime.date.fromisoformat(source_date)
    return datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=fold)


def local_timestamp(source_date: str, hour: int, minute: int, zone: datetime.tzinfo, fold: int = 0) -> float:
    return local_datetime(source_date, hour, minute, zone, fold).timestamp()


def is_repeated_minute(source_date: str, hour: int, minute: int, zone: datetime.tzinfo) -> bool:
    """True inside a fall-back hour (the wall minute happens twice: the first occurrence has the larger offset)."""
    first = local_datetime(source_date, hour, minute, zone, 0).utcoffset()
    second = local_datetime(source_date, hour, minute, zone, 1).utcoffset()
    return first is not None and second is not None and first > second


class WallClockResolver:
    """Local HH:MM -> timestamp for one file, deterministic in file order (DST rule in the module docstring)."""

    def __init__(self, source_date: str, zone: datetime.tzinfo) -> None:
        self.source_date = source_date
        self.zone = zone
        self.latest_repeated_minute = -1
        self.past_fall_back = False

    def timestamp(self, hour: int, minute: int) -> float:
        wall_minute = hour * 60 + minute
        fold = 0
        if is_repeated_minute(self.source_date, hour, minute, self.zone):
            if wall_minute < self.latest_repeated_minute:
                self.past_fall_back = True   # the clock went back: this and later repeats are the 2nd pass
            self.latest_repeated_minute = max(self.latest_repeated_minute, wall_minute)
            fold = 1 if self.past_fall_back else 0
        return local_timestamp(self.source_date, hour, minute, self.zone, fold)


class Segment:
    """One header-shaped line and the lines after it, with lengths kept up to date (linear folding).

    `parts` is a list of lines and folded-in Segments (a tree, flattened once at the end), so folding
    a segment into the one before it is O(1) however often it cascades.
    """

    def __init__(self, name: str, hh: str, mm: str, header_line: str, header_end: int) -> None:
        self.name, self.hh, self.mm = name, hh, mm
        self.header_end = header_end
        self.parts: List = [header_line]
        self.text_length = len(header_line)                # len("\n".join(all lines)), header line whole
        self.content_end = len(header_line)               # text_length up to the last non-blank line
        # Whether the BODY (the header line's text after `**Name** (HH:MM): `, then the other lines)
        # has a non-blank line yet: the body of `**X** (10:00): <spaces>` is "", length 0.
        self.body_has_content = bool(header_line[header_end:].strip())

    def append_line(self, line: str) -> None:
        self.parts.append(line)
        self.text_length += 1 + len(line)
        if line.strip():
            self.content_end = self.text_length
            self.body_has_content = True

    def fold_in(self, other: "Segment") -> None:
        """Append `other`'s whole text (its header line included) as plain lines of this entry."""
        self.parts.append(other)
        self.text_length += 1 + other.text_length
        # other's header line is non-blank, so its last non-blank line is the new last one.
        self.content_end = self.text_length - (other.text_length - other.content_end)
        self.body_has_content = True

    def body_length(self) -> int:
        """Exactly len(self.body()): the body with trailing blank lines stripped, header text excluded."""
        return self.content_end - self.header_end if self.body_has_content else 0

    def lines(self) -> List[str]:
        flat: List[str] = []
        stack = [iter(self.parts)]
        while stack:
            item = next(stack[-1], None)
            if item is None:
                stack.pop()
            elif isinstance(item, Segment):
                stack.append(iter(item.parts))
            else:
                flat.append(item)
        return flat

    def body(self) -> str:
        lines = self.lines()
        lines[0] = lines[0][self.header_end:]
        return "\n".join(strip_trailing_blank_lines(lines))


def candidate_segments(text: str) -> Iterator[Segment]:
    """A Segment per line shaped like a header, in file order (each complete when yielded)."""
    current: Optional[Segment] = None
    for line in text.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]   # CRLF files parse like LF
        header = ENTRY_HEADER.match(line)
        if header is not None and int(header.group(2)) < 24 and int(header.group(3)) < 60:
            if current is not None:
                yield current
            current = Segment(header.group(1), header.group(2), header.group(3), line, header.end())
        elif current is not None:
            current.append_line(line)
    if current is not None:
        yield current


def raw_entries(text: str, agent_name: str, counts: "collections.Counter"):
    """(name, HH, MM, body) per real header, in file order (forged long agent headers folded back)."""
    kept: List[Segment] = []
    for segment in candidate_segments(text):
        kept.append(segment)
        # An agent entry longer than the daemon can write is pasted text, not a header: its line and
        # body go back into the entry before it (or are dropped before the first entry). Repeat,
        # since folding can make the receiving agent entry too long in turn.
        while kept and kept[-1].name == agent_name and kept[-1].body_length() > MAX_ASSISTANT_BODY_CHARS:
            forged = kept.pop()
            counts["refused_long_assistant"] += 1
            if kept:
                kept[-1].fold_in(forged)
    for segment in kept:
        yield segment.name, segment.hh, segment.mm, segment.body()


def parse_transcript(path: Path, owner_name: str, agent_name: str, zone: datetime.tzinfo,
                     before_ts: Optional[float] = None) -> ParsedTranscript:
    """Entries of one transcript (rules in the module docstring); raises TranscriptRefused."""
    parsed = ParsedTranscript(transcript_date(path))
    per_minute = collections.Counter()
    clock = WallClockResolver(parsed.source_date, zone)
    for name, hh, mm, body in raw_entries(read_transcript_text(path), agent_name, parsed.counts):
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
        try:
            ts = round(clock.timestamp(int(hh), int(mm)) + INDEX_TS_STEP * index_in_minute, 3)
        except (OverflowError, ValueError, OSError):
            ts = -1.0
        if ts < 0:   # before 1970 or not representable here: skip this entry, never the import
            parsed.counts["skipped_bad_time"] += 1
            continue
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
