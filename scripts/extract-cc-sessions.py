#!/usr/bin/env python3
"""Extract Claude Code session transcripts into memory/daily/ fragments.

Runs as a pre-step of the daily consolidation trigger (like the journal export).
Scans CC session JSONL files modified since --since, takes the user/assistant
text turns, and writes them to memory/daily/ as `<day>_<HH-MM-SS>_<sid8>_cc.md`.

Incremental by design, so a chat session that stays open for days is captured
every night, not just the first one:
  - Each session has a high-water mark: the timestamp of the last turn already
    written, plus the ids of turns written just below it (turns can be appended
    slightly out of timestamp order). Only turns the mark does not cover are emitted.
  - The mark lives in a per-session state file (default
    `<workspace>/cache/extract-cc-sessions-state.json`). Fragments also carry it
    in their header (`Last message`), so a missing or corrupt state file falls
    back to fragments still on disk; with neither, the window start is the floor.
  - New turns are grouped by the Pacific-time day of their own timestamp (not the
    file mtime), one fragment per (session, day), so a session spanning midnight
    lands each turn in the right day's fragment.
  - Re-running is idempotent: a second run finds nothing past the mark.

Usage:
  python3 scripts/extract-cc-sessions.py [--since YYYY-MM-DD] [--dry-run]
      [--output-dir DIR] [--state-file FILE]

Default --since: yesterday (PT). Turns before --since 00:00 PT are not emitted,
except that a session with a mark resumes from its mark (up to MAX_CATCH_UP earlier),
so a missed night is caught up the next night. Python 3.9 compatible (launchd may run the system interpreter).
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

WORKSPACE = Path(os.environ.get("MINERU_HOME", str(Path.home() / ".mineru"))).expanduser()
MEMORY_DAILY = WORKSPACE / "memory" / "daily"
DEFAULT_STATE_FILE = WORKSPACE / "cache" / "extract-cc-sessions-state.json"
# Claude Code names each project dir after the workspace's absolute path with
# every "/" and "." replaced by "-" (e.g. /Users/alice/.mineru ->
# -Users-alice--mineru). Derive it from MINERU_HOME so this tracks whatever
# workspace the CLI runs from rather than a hardcoded install path.
_MINERU_HOME = os.environ.get("MINERU_HOME", str(Path.home() / ".mineru"))
_CC_PROJECT_SLUG = _MINERU_HOME.replace("/", "-").replace(".", "-")
CC_PROJECT_DIRS = [
    Path.home() / ".claude" / "projects" / _CC_PROJECT_SLUG,
]
PT = ZoneInfo("America/Los_Angeles")

# Interactive sessions shorter than this are noise (a stray prompt, an aborted turn).
MIN_SESSION_MESSAGES = 3
# Every scheduled job opens with this prompt (see run_cc_job in cc-job-lib.sh). A job
# that wrote its brief in one or two turns is still a real event for the day's memory.
RECURRING_JOB_PROMPT_RE = re.compile(r"^Read \S*recurring/[\w.-]+\.md and execute the job\.")
# A busy day is split across several fragments of this many turns; nothing is dropped.
MESSAGES_PER_FRAGMENT = 100
# Drop state for sessions untouched this long, so the state file stays small.
STATE_RETENTION_DAYS = 90
STATE_VERSION = 1
# Turns can be written a little out of timestamp order (a queued message is stamped when
# typed, appended later), so turns this close below the mark are matched by id, not time.
RECENT_TURN_WINDOW = timedelta(minutes=30)
# After a missed night, a session with a mark resumes from the mark, but never further
# back than this before --since (a session idle for weeks has nothing in between anyway).
MAX_CATCH_UP = timedelta(days=7)

FRAGMENT_HEAD_BYTES = 2000
SESSION_ID_LINE_RE = re.compile(r"^- \*\*Session ID\*\*: (\S+)", re.MULTILINE)
LAST_MESSAGE_LINE_RE = re.compile(r"^- \*\*Last message\*\*: (\S+)", re.MULTILINE)
LEGACY_FRAGMENT_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})_")


class HighWaterMark:
    """Where extraction stopped for one session.

    - timestamp: the latest turn already written.
    - covered_through: every turn at or before this instant counts as written.
    - recent_ids: id -> timestamp of turns written in (covered_through, timestamp]; a
      turn in that band counts as written only if its id is listed here.

    A mark read from a fragment header has covered_through == timestamp (no ids).
    """

    def __init__(self, timestamp: datetime, covered_through: datetime,
                 recent_ids: Optional[Dict[str, datetime]] = None):
        self.timestamp = timestamp
        self.covered_through = min(covered_through, timestamp)
        self.recent_ids = dict(recent_ids or {})

    def covers(self, message_timestamp: datetime, turn_id: str) -> bool:
        if message_timestamp <= self.covered_through:
            return True
        if message_timestamp > self.timestamp:
            return False
        return turn_id in self.recent_ids


def advance_mark(previous: Optional[HighWaterMark], written: List[dict]) -> HighWaterMark:
    """The mark after writing `written` on top of `previous` (ids carried forward, band pruned)."""
    latest = max(m["timestamp"] for m in written)
    covered_through = latest - RECENT_TURN_WINDOW
    recent_ids: Dict[str, datetime] = {}
    if previous is not None:
        latest = max(latest, previous.timestamp)
        covered_through = max(latest - RECENT_TURN_WINDOW, previous.covered_through)
        recent_ids.update(previous.recent_ids)
    for message in written:
        recent_ids[message["turn_id"]] = message["timestamp"]
    covered_through = min(covered_through, latest)
    kept = {turn_id: ts for turn_id, ts in recent_ids.items() if ts > covered_through}
    return HighWaterMark(latest, covered_through, kept)


def parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    yesterday = (datetime.now(PT) - timedelta(days=1)).strftime("%Y-%m-%d")
    p.add_argument("--since", default=yesterday, help="Extract turns on or after this date, 00:00 PT (YYYY-MM-DD)")
    p.add_argument("--dry-run", action="store_true", help="Print what would be written without writing anything")
    p.add_argument("--output-dir", default=str(MEMORY_DAILY), help="Where fragments go (default: memory/daily)")
    p.add_argument("--state-file", default=str(DEFAULT_STATE_FILE), help="Per-session high-water marks (JSON)")
    return p.parse_args()


def parse_cc_timestamp(raw) -> Optional[datetime]:
    """Parse a CC transcript timestamp like 2026-01-02T03:04:05.678Z into an aware UTC datetime."""
    if not isinstance(raw, str) or not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python 3.9's fromisoformat only takes 3- or 6-digit fractions: pad or cut to 6.
    match = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", text)
    if not match:
        return None
    base, fraction, offset = match.groups()
    normalized = base + ("." + (fraction + "000000")[:6] if fraction else "") + offset
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def extract_messages(jsonl_path: Path) -> List[dict]:
    """Extract user/assistant text turns from a CC session JSONL, in file order.

    Each turn is {role, text, timestamp (aware UTC or None), turn_id (the entry uuid)}. A turn with no
    parsable timestamp inherits the previous turn's, since entries are appended in order.
    """
    messages = []
    previous_timestamp = None
    with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue

            entry_type = entry.get("type")
            if entry_type not in ("user", "assistant"):
                continue
            # Subagent turns inlined into the parent transcript are not the conversation.
            if entry.get("isSidechain"):
                continue

            timestamp = parse_cc_timestamp(entry.get("timestamp")) or previous_timestamp
            previous_timestamp = timestamp

            msg = entry.get("message") or {}
            if not isinstance(msg, dict):
                continue
            content = msg.get("content", "")

            if isinstance(content, list):
                text_parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                text = "\n".join(t for t in text_parts if t)
            elif isinstance(content, str):
                text = content
            else:
                continue

            if not text or not text.strip() or text.startswith("/"):
                continue

            role = msg.get("role", entry_type)
            turn_id = entry.get("uuid")
            if not isinstance(turn_id, str) or not turn_id:
                # CC stamps every entry with a uuid; derive a stable id if one is ever missing.
                stamp = format_utc_timestamp(timestamp) if timestamp else ""
                turn_id = "sha1:" + hashlib.sha1(f"{role}\0{stamp}\0{text}".encode("utf-8")).hexdigest()
            messages.append({
                "role": role,
                "text": text,
                "timestamp": timestamp,
                "turn_id": turn_id,
            })

    return messages


def is_recurring_job_session(messages: List[dict]) -> bool:
    """True when the session's first message is a scheduled job's opening prompt."""
    if not messages:
        return False
    return bool(RECURRING_JOB_PROMPT_RE.match(messages[0]["text"].strip()))


def load_state(state_path: Path) -> Dict[str, dict]:
    """Per-session state keyed by session id; a missing or corrupt file reads as empty."""
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        sessions = raw.get("sessions", {})
        if not isinstance(sessions, dict):
            raise ValueError("sessions is not an object")
        return {k: v for k, v in sessions.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError) as error:
        print(f"WARNING: unreadable state file {state_path} ({error}); falling back to fragments on disk",
              file=sys.stderr)
        return {}


def save_state(state_path: Path, sessions: Dict[str, dict], now: datetime) -> None:
    """Write state atomically, dropping sessions not extracted from in STATE_RETENTION_DAYS."""
    cutoff = now - timedelta(days=STATE_RETENTION_DAYS)
    kept = {}
    for session_id, entry in sessions.items():
        updated = parse_cc_timestamp(entry.get("updated"))
        if updated is not None and updated >= cutoff:
            kept[session_id] = entry
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = state_path.with_name(state_path.name + ".tmp")
    temp_path.write_text(json.dumps({"version": STATE_VERSION, "sessions": kept}, indent=2, sort_keys=True),
                         encoding="utf-8")
    os.replace(str(temp_path), str(state_path))


def mark_from_state(entry: Optional[dict]) -> Optional[HighWaterMark]:
    if not entry:
        return None
    timestamp = parse_cc_timestamp(entry.get("last_timestamp"))
    if timestamp is None:
        return None
    # Missing or unreadable fields fall back to "everything up to the mark is written".
    covered_through = parse_cc_timestamp(entry.get("covered_through")) or timestamp
    recent_ids: Dict[str, datetime] = {}
    raw_ids = entry.get("recent_ids")
    if isinstance(raw_ids, dict):
        for turn_id, raw_ts in raw_ids.items():
            parsed = parse_cc_timestamp(raw_ts)
            if isinstance(turn_id, str) and parsed is not None:
                recent_ids[turn_id] = parsed
    else:
        covered_through = timestamp
    return HighWaterMark(timestamp, covered_through, recent_ids)


def marks_from_fragments(output_dir: Path) -> Dict[str, HighWaterMark]:
    """High-water marks recorded in fragments still on disk, keyed by session id.

    Fragments from before the `Last message` header existed fall back to the time
    in their filename, which was the transcript's mtime when they were written.
    """
    marks: Dict[str, HighWaterMark] = {}
    if not output_dir.exists():
        return marks
    for fragment in output_dir.glob("*_cc.md"):
        try:
            with open(fragment, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(FRAGMENT_HEAD_BYTES)
        except OSError:
            continue
        # Header only: a quoted header line inside the conversation must not count.
        head = head.split("## Conversation", 1)[0]
        session_match = SESSION_ID_LINE_RE.search(head)
        if not session_match:
            continue
        timestamp = None
        last_match = LAST_MESSAGE_LINE_RE.search(head)
        if last_match:
            timestamp = parse_cc_timestamp(last_match.group(1))
        else:
            name_match = LEGACY_FRAGMENT_NAME_RE.match(fragment.name)
            if name_match:
                try:
                    local = datetime.strptime(name_match.group(1) + " " + name_match.group(2), "%Y-%m-%d %H-%M-%S")
                    timestamp = local.replace(tzinfo=PT).astimezone(timezone.utc)
                except ValueError:
                    timestamp = None
        if timestamp is None:
            continue
        session_id = session_match.group(1)
        existing = marks.get(session_id)
        if existing is None or timestamp > existing.timestamp:
            marks[session_id] = HighWaterMark(timestamp, timestamp)
    return marks


def choose_mark(state_mark: Optional[HighWaterMark],
                fragment_mark: Optional[HighWaterMark]) -> Optional[HighWaterMark]:
    """The state file's mark unless a fragment on disk is strictly later.

    State is preferred at equal timestamps because it names the exact turns written
    there; a fragment header only says "everything up to this instant".
    """
    if state_mark is None:
        return fragment_mark
    if fragment_mark is not None and fragment_mark.timestamp > state_mark.timestamp:
        return fragment_mark
    return state_mark


def extraction_floor(window_start: datetime, mark: Optional[HighWaterMark]) -> datetime:
    """Earliest turn eligible this run.

    Without a mark, --since 00:00 PT. With one, the mark if it is earlier (so a missed
    night's turns are still picked up), capped at MAX_CATCH_UP before --since.
    """
    if mark is None:
        return window_start
    return max(min(window_start, mark.timestamp), window_start - MAX_CATCH_UP)


def select_new_messages(messages: List[dict], window_start: datetime,
                        mark: Optional[HighWaterMark]) -> List[dict]:
    """Turns at or after the floor that the high-water mark does not already cover."""
    floor = extraction_floor(window_start, mark)
    selected = []
    for message in messages:
        timestamp = message["timestamp"]
        if timestamp is None or timestamp < floor:
            continue
        if mark is not None and mark.covers(timestamp, message["turn_id"]):
            continue
        selected.append(message)
    return selected


def group_by_local_day(messages: List[dict]) -> Dict[str, List[dict]]:
    groups: Dict[str, List[dict]] = {}
    for message in messages:
        day = message["timestamp"].astimezone(PT).strftime("%Y-%m-%d")
        groups.setdefault(day, []).append(message)
    return groups


def render_fragment(session_id: str, day: str, messages: List[dict], part: int, parts: int) -> str:
    first_local = messages[0]["timestamp"].astimezone(PT).strftime("%H:%M")
    last_local = messages[-1]["timestamp"].astimezone(PT).strftime("%H:%M")
    lines = [
        f"# Session: {day} (Claude Code)",
        "",
        f"- **Session ID**: {session_id}",
        "- **Source**: claude-code",
        f"- **Messages**: {len(messages)}",
        f"- **Span (PT)**: {first_local}-{last_local}",
        f"- **Last message**: {format_utc_timestamp(max(m['timestamp'] for m in messages))}",
    ]
    if parts > 1:
        lines.append(f"- **Part**: {part} of {parts} for this session on this day")
    lines += ["", "## Conversation", ""]
    for message in messages:
        lines.append(f"{message['role']}: {message['text']}")
        lines.append("")
    return "\n".join(lines)


def unique_fragment_path(output_dir: Path, day: str, last_timestamp: datetime, session_id: str,
                         taken: Set[str]) -> Path:
    stem = f"{day}_{last_timestamp.astimezone(PT).strftime('%H-%M-%S')}_{session_id[:8]}"
    candidate = output_dir / f"{stem}_cc.md"
    suffix = 2
    while candidate.exists() or candidate.name in taken:
        candidate = output_dir / f"{stem}-{suffix}_cc.md"
        suffix += 1
    taken.add(candidate.name)
    return candidate


def state_entry_for(mark: HighWaterMark, file_size: int, now: datetime) -> dict:
    return {
        "last_timestamp": format_utc_timestamp(mark.timestamp),
        "covered_through": format_utc_timestamp(mark.covered_through),
        "recent_ids": {turn_id: format_utc_timestamp(ts) for turn_id, ts in sorted(mark.recent_ids.items())},
        "file_size": file_size,
        "updated": format_utc_timestamp(now),
    }


def write_fragment_atomically(fragment_path: Path, content: str) -> None:
    """Write via a dot-temp file the consolidation's `<day>_*.md` globs never match."""
    temp_path = fragment_path.with_name("." + fragment_path.name + ".tmp")
    temp_path.write_text(content, encoding="utf-8")
    os.replace(str(temp_path), str(fragment_path))


def main():
    args = parse_args()
    output_dir = Path(args.output_dir).expanduser()
    state_path = Path(args.state_file).expanduser()
    now = datetime.now(timezone.utc)

    window_start = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=PT)
    since_ts = window_start.timestamp()

    session_files: List[Path] = []
    for proj_dir in CC_PROJECT_DIRS:
        if proj_dir.exists():
            session_files.extend(proj_dir.glob("*.jsonl"))
    session_files.sort(key=lambda p: p.stat().st_mtime)

    if not session_files:
        print("No CC project dirs found", file=sys.stderr)
        sys.exit(1)

    if not args.dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        # One run at a time: a manual run overlapping the nightly one would write turns twice.
        lock_file = open(str(state_path) + ".lock", "w")
        fcntl.flock(lock_file, fcntl.LOCK_EX)

    state = load_state(state_path)
    fragment_marks = marks_from_fragments(output_dir)

    candidates = [f for f in session_files if f.stat().st_mtime >= since_ts]
    print(f"Found {len(candidates)} session(s) modified since {args.since}")

    written_fragments = 0
    written_sessions = 0
    taken_names: Set[str] = set()
    for sf in candidates:
        session_id = sf.stem
        short_id = session_id[:12]
        file_size = sf.stat().st_size

        messages = extract_messages(sf)
        if len(messages) < MIN_SESSION_MESSAGES and not is_recurring_job_session(messages):
            print(f"  Skip {short_id}... ({len(messages)} messages, too short)")
            continue

        state_entry = state.get(session_id)
        recorded_size = state_entry.get("file_size") if state_entry else None
        if isinstance(recorded_size, int) and file_size < recorded_size:
            print(f"  Note {short_id}... transcript shrank since last run (rewritten?); "
                  f"resuming from the last extracted timestamp")
        mark = choose_mark(mark_from_state(state_entry), fragment_marks.get(session_id))

        new_messages = select_new_messages(messages, window_start, mark)
        if not new_messages:
            reason = f"nothing new since {format_utc_timestamp(mark.timestamp)}" if mark else "no turns in window"
            print(f"  Up to date {short_id}... ({reason})")
            continue

        for day, day_messages in sorted(group_by_local_day(new_messages).items()):
            chunks = [day_messages[i:i + MESSAGES_PER_FRAGMENT]
                      for i in range(0, len(day_messages), MESSAGES_PER_FRAGMENT)]
            for index, chunk in enumerate(chunks, start=1):
                content = render_fragment(session_id, day, chunk, index, len(chunks))
                fragment_path = unique_fragment_path(output_dir, day, chunk[-1]["timestamp"], session_id, taken_names)
                if args.dry_run:
                    print(f"  Would write {fragment_path.name} ({len(content)} chars, {len(chunk)} msgs)")
                    continue
                write_fragment_atomically(fragment_path, content)
                print(f"  Wrote {fragment_path.name} ({len(content)} chars, {len(chunk)} msgs)")
                written_fragments += 1

        if not args.dry_run:
            state[session_id] = state_entry_for(advance_mark(mark, new_messages), file_size, now)
            save_state(state_path, state, now)
            written_sessions += 1

    print(f"\nExtracted {written_fragments} fragment(s) from {written_sessions} session(s)")


if __name__ == "__main__":
    main()
