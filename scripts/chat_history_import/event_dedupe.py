"""Skip transcript entries the web chat already shows (read-only scan of the event log).

Sources: `<chat_dir>/events.jsonl` and every regular `*.jsonl` we own in `<chat_dir>/archive/`
(conversation events of ANY origin: the daemon logs web messages to the transcript too, and
mirrored Telegram traffic is already in the log). Nothing is written.

Rules (`M` = the start of the entry's minute):
  - owner, plain text: a `user_msg` with the identical body whose ts is in
    [M - OWNER_WINDOW, M + 60 + OWNER_WINDOW].
  - owner, media: a `user_msg` in that window carrying an attachment of the same kind whose
    caption matches: the same body, or (the daemon logs metadata, not a caption, for these)
    a photo entry holding the daemon's default caption with an empty web caption, or any
    voice / document / video entry.
  - assistant: the bubble_final bodies of one turn (`turn_id`; a bubble without one stands
    alone), joined in seq order, EQUAL the entry's body, or (excerpt: the body ends `...`)
    START WITH it minus the `...`; both sides with whitespace runs collapsed to one space and
    trimmed (a short full reply like "Done." never matches a longer turn); some bubble of that turn has ts in
    [M - ASSISTANT_LOOKBACK, M + 60 + OWNER_WINDOW] (the daemon logs the excerpt as the turn
    ends, after its bubbles).
  - One to one: each web message or turn absorbs at most one entry. All candidate pairs are
    ranked by distance in time (to the nearest point of the entry's minute, since transcript
    times have minute resolution) and assigned nearest first (`find_duplicates`).

Python 3.9, stdlib only.
"""

import bisect
import collections
import os
import re
import stat
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from lib import chat_event_log

OWNER_WINDOW = 120.0
ASSISTANT_LOOKBACK = 1800.0
MINUTE = 60.0
# No turn runs longer than this, so older turns are never scanned.
MAX_TURN_SECONDS = 6 * 3600.0
EXCERPT_SUFFIX = "..."
WHITESPACE_RUN = re.compile(r"\s+")
DEFAULT_PHOTO_CAPTION = re.compile(r".{1,200} sent (?:this image|[0-9]{1,3} images):")
METADATA_ONLY_KINDS = frozenset({"voice", "document", "video"})


def collapse(text: str) -> str:
    return WHITESPACE_RUN.sub(" ", text).strip()


def owned_regular(path: Path) -> bool:
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()


def log_files(chat_dir: Path) -> List[Path]:
    files = []
    live = Path(chat_dir) / chat_event_log.LOG_FILENAME
    if owned_regular(live):
        files.append(live)
    archive_dir = Path(chat_dir) / chat_event_log.ARCHIVE_DIRNAME
    try:
        info = os.lstat(str(archive_dir))
    except OSError:
        return files
    if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
        for entry in sorted(os.scandir(str(archive_dir)), key=lambda item: item.name):
            if entry.name.endswith(".jsonl") and owned_regular(Path(entry.path)):
                files.append(Path(entry.path))
    return files


def attachment_kinds(event: Dict) -> frozenset:
    meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
    attachments = meta.get("attachments")
    if not isinstance(attachments, list):
        return frozenset()
    return frozenset(item.get("kind") for item in attachments if isinstance(item, dict))


class WebChatIndex:
    """What the web chat already holds, indexed for the dedupe rules above."""

    def __init__(self) -> None:
        self.owner_messages: List[Tuple[float, str, frozenset]] = []   # (ts, body, attachment kinds), by ts
        self.owner_ts: List[float] = []
        self.turns: List[Tuple[float, float, str]] = []                # (first ts, last ts, collapsed text)
        self.turn_first_ts: List[float] = []
        self.event_count = 0

    @classmethod
    def from_chat_dir(cls, chat_dir: Path) -> "WebChatIndex":
        index = cls()
        seen_seqs = set()
        bubbles_by_turn: "collections.OrderedDict" = collections.OrderedDict()
        for path in log_files(chat_dir):
            for event in chat_event_log.iter_log_events(path):
                seq, ts = event.get("seq"), event.get("ts")
                if type(seq) is not int or seq in seen_seqs or type(ts) not in (int, float):
                    continue
                seen_seqs.add(seq)
                index.event_count += 1
                body = event.get("body") if isinstance(event.get("body"), str) else ""
                if event.get("type") == "user_msg":
                    index.owner_messages.append((float(ts), body, attachment_kinds(event)))
                elif event.get("type") == "bubble_final":
                    turn_key = ("turn", event["turn_id"]) if isinstance(event.get("turn_id"), str) else ("seq", seq)
                    bubbles_by_turn.setdefault(turn_key, []).append((seq, float(ts), body))
        index.owner_messages.sort(key=lambda item: item[0])
        index.owner_ts = [item[0] for item in index.owner_messages]
        for bubbles in bubbles_by_turn.values():
            bubbles.sort()
            stamps = [bubble[1] for bubble in bubbles]
            index.turns.append((min(stamps), max(stamps), collapse(" ".join(bubble[2] for bubble in bubbles))))
        index.turns.sort(key=lambda item: item[0])
        index.turn_first_ts = [turn[0] for turn in index.turns]
        return index

    def owner_candidates(self, minute_start: float):
        low = bisect.bisect_left(self.owner_ts, minute_start - OWNER_WINDOW)
        high = bisect.bisect_right(self.owner_ts, minute_start + MINUTE + OWNER_WINDOW)
        return self.owner_messages[low:high]

    def owner_matches_for(self, entry: Dict) -> List[Tuple[float, Tuple[str, int]]]:
        """(distance in s, web event key) for every web message this owner entry could be."""
        minute_start = entry["ts"] - (entry["ts"] % MINUTE)
        low = bisect.bisect_left(self.owner_ts, minute_start - OWNER_WINDOW)
        high = bisect.bisect_right(self.owner_ts, minute_start + MINUTE + OWNER_WINDOW)
        return [(distance_to_minute(ts, minute_start), ("owner", position))
                for position, (ts, body, kinds) in enumerate(self.owner_messages[low:high], start=low)
                if owner_matches(entry, body, kinds)]

    def assistant_matches_for(self, entry: Dict) -> List[Tuple[float, Tuple[str, int]]]:
        """(distance in s, web turn key) for every web turn this assistant entry could be."""
        minute_start = entry["ts"] - (entry["ts"] % MINUTE)
        is_excerpt = entry["body"].endswith(EXCERPT_SUFFIX)
        needle = collapse(entry["body"][:-len(EXCERPT_SUFFIX)] if is_excerpt else entry["body"])
        if not needle:
            return []
        # Turns starting before the window's end; one of their bubbles must land in the window.
        low = bisect.bisect_left(self.turn_first_ts, minute_start - ASSISTANT_LOOKBACK - MAX_TURN_SECONDS)
        high = bisect.bisect_right(self.turn_first_ts, minute_start + MINUTE + OWNER_WINDOW)
        found = []
        for position, (first_ts, last_ts, text) in enumerate(self.turns[low:high], start=low):
            if last_ts < minute_start - ASSISTANT_LOOKBACK:
                continue
            if (text.startswith(needle) if is_excerpt else text == needle):
                found.append((distance_to_minute(last_ts, minute_start), ("turn", position)))
        return found

    def find_duplicates(self, entries: List[Dict]) -> Dict[int, str]:
        """{entry index: "duplicate_owner" | "duplicate_assistant"}, one entry per web event at most.

        Every possible (entry, web event) pair is ranked by distance in time and assigned
        greedily, nearest first, so a web message or turn absorbs only the transcript entry
        closest to it and the others stay importable.
        """
        pairs = []
        for entry_index, entry in enumerate(entries):
            matches = self.owner_matches_for(entry) if entry["role"] == "owner" else self.assistant_matches_for(entry)
            for distance, web_key in matches:
                pairs.append((distance, entry["ts"], entry["hid"], entry_index, web_key))
        pairs.sort(key=lambda pair: pair[:3])
        used_entries, used_web, reasons = set(), set(), {}
        for _, _, _, entry_index, web_key in pairs:
            if entry_index in used_entries or web_key in used_web:
                continue
            used_entries.add(entry_index)
            used_web.add(web_key)
            reasons[entry_index] = "duplicate_owner" if web_key[0] == "owner" else "duplicate_assistant"
        return reasons


def distance_to_minute(event_ts: float, minute_start: float) -> float:
    """Seconds from `event_ts` to the nearest point of the entry's minute (0 inside it)."""
    if event_ts < minute_start:
        return minute_start - event_ts
    return max(0.0, event_ts - (minute_start + MINUTE))


def owner_matches(entry: Dict, web_body: str, web_kinds: frozenset) -> bool:
    kind = entry["media_kind"]
    if kind is None:
        return not web_kinds and web_body == entry["body"]
    if kind not in web_kinds:
        return False
    if web_body == entry["body"] or kind in METADATA_ONLY_KINDS:
        return True
    return not web_body and DEFAULT_PHOTO_CAPTION.fullmatch(entry["body"]) is not None
