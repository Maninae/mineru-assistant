"""CLI: import Telegram transcripts into `<chat_dir>/history/imported.jsonl` (exact command: `__init__.py`).

Flow: parse every transcript (`transcript_parser`), keep one version per date (the one with more
entries), drop entries the web chat already shows (`event_dedupe`), then under the store's lock
merge by hid with what is already stored (existing entries kept, new ones added, nothing doubled)
and rewrite the store atomically. `--dry-run` stops before the lock and writes nothing (no dir, no
lock file). `--remove` moves the store aside. Output is counts only.

Python 3.9, stdlib only.
"""

import argparse
import collections
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# `lib/` sits beside `scripts/` in the engine checkout.
ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # noqa: E402

from chat_history_import.event_dedupe import WebChatIndex  # noqa: E402
from chat_history_import.transcript_parser import (  # noqa: E402
    TranscriptRefused, parse_transcript, transcript_date,
)
from lib import chat_history_store  # noqa: E402
from lib.chat_event_log import ensure_chat_dir  # noqa: E402

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_BAD_ARGS = 2
DEFAULT_TIMEZONE = "America/Los_Angeles"
TRANSCRIPT_GLOB = "*_telegram.md"
LANDLINE_CONFIG_NAME = "landline.json"
WRITE_RESULT_KEYS = ("imported", "already_imported", "store_entries", "store_bytes", "store_bytes_estimate")
MAX_LANDLINE_CONFIG_BYTES = 1024 * 1024


class BadArguments(Exception):
    """An argument the import cannot run with (exit 2); the message is safe to print."""


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="chat_history_import", description=__doc__.splitlines()[0])
    parser.add_argument("--chat-dir", required=True, help="the web chat dir (absolute, must exist)")
    parser.add_argument("--transcripts", action="append", default=[],
                        help="a YYYY-MM-DD_telegram.md file or a dir of them (repeatable)")
    parser.add_argument("--before", help="skip entries at or after this ISO-8601 instant")
    parser.add_argument("--timezone", help="zone of the transcript times (default: landline.json)")
    parser.add_argument("--owner-name", help="owner's name in the transcripts (default: landline.json)")
    parser.add_argument("--agent-name", help="assistant's name in the transcripts (default: landline.json)")
    parser.add_argument("--workspace", help="workspace root (default $MINERU_HOME or ~/.mineru)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="parse and count; write nothing")
    mode.add_argument("--remove", action="store_true", help="move the store aside (never deleted)")
    return parser


def read_landline_config(workspace: Path) -> Dict:
    """`<workspace>/landline.json` as a dict, or {} when absent or unreadable (defaults only)."""
    path = workspace / LANDLINE_CONFIG_NAME
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_LANDLINE_CONFIG_BYTES + 1)
        config = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_LANDLINE_CONFIG_BYTES else {}
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {}
    return config if isinstance(config, dict) else {}


def configured_string(config: Dict, key: str) -> Optional[str]:
    value = config.get(key)
    return value if isinstance(value, str) and value.strip() else None


def resolve_chat_dir(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        raise BadArguments("--chat-dir must be absolute")
    if path.is_symlink() or not path.is_dir():
        raise BadArguments("--chat-dir must be an existing directory")
    try:
        return ensure_chat_dir(path)
    except PermissionError:
        raise BadArguments("--chat-dir is not a private directory owned by this user")


def resolve_zone(name: str) -> datetime.tzinfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise BadArguments("unknown --timezone")


def parse_before(raw: Optional[str], zone: datetime.tzinfo) -> Optional[float]:
    if raw is None:
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        instant = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise BadArguments("--before must be an ISO-8601 date or date-time")
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=zone)
    return instant.timestamp()


def transcript_paths(raw_paths: List[str], counts: "collections.Counter") -> List[Path]:
    """Files in argument order (dirs: their `*_telegram.md`, sorted); an explicit bad name is exit 2."""
    found: List[Path] = []
    for raw in raw_paths:
        path = Path(raw).expanduser()
        if path.is_dir():
            for candidate in sorted(path.glob(TRANSCRIPT_GLOB)):
                try:
                    transcript_date(candidate)
                except TranscriptRefused:
                    counts["refused_files"] += 1
                    continue
                if candidate.is_file():
                    found.append(candidate)
            continue
        if not path.is_file():
            raise BadArguments("--transcripts path does not exist")
        try:
            transcript_date(path)
        except TranscriptRefused:
            raise BadArguments("transcript file names must be YYYY-MM-DD_telegram.md")
        found.append(path)
    return found


def parse_all(paths: List[Path], owner: str, agent: str, zone: datetime.tzinfo, before_ts: Optional[float],
              counts: "collections.Counter") -> List[Dict]:
    """Entries from every file, one version per date (more entries wins; a tie keeps the first)."""
    by_date: Dict[str, object] = {}
    seen_files = set()
    for path in paths:
        resolved = path.resolve()
        if resolved in seen_files:
            continue
        seen_files.add(resolved)
        try:
            parsed = parse_transcript(path, owner, agent, zone, before_ts)
        except TranscriptRefused:
            counts["refused_files"] += 1
            continue
        counts["files"] += 1
        counts["entries"] += parsed.header_count
        counts.update(parsed.counts)
        current = by_date.get(parsed.source_date)
        if current is None:
            by_date[parsed.source_date] = parsed
        elif parsed.header_count > current.header_count:
            counts["dropped_other_version"] += len(current.entries)
            by_date[parsed.source_date] = parsed
        else:
            counts["dropped_other_version"] += len(parsed.entries)
    entries: List[Dict] = []
    for parsed in by_date.values():
        entries.extend(parsed.entries)
    return entries


def drop_web_duplicates(entries: List[Dict], chat_dir: Path, counts: "collections.Counter") -> List[Dict]:
    reasons = WebChatIndex.from_chat_dir(chat_dir).find_duplicates(entries)
    kept = []
    for entry_index, entry in enumerate(entries):
        if entry_index in reasons:
            counts["skipped_" + reasons[entry_index]] += 1
        else:
            kept.append(entry)
    return kept


def merge_with_store(existing: List[Dict], new_entries: List[Dict],
                     counts: "collections.Counter") -> List[Dict]:
    """Existing entries kept as they are; new hids added once."""
    known = {entry["hid"] for entry in existing}
    merged = list(existing)
    for entry in new_entries:
        if entry["hid"] in known:
            counts["already_imported"] += 1
            continue
        known.add(entry["hid"])
        merged.append(entry)
        counts["imported"] += 1
    return merged


def run_remove(chat_dir: Path) -> int:
    history_dir = chat_history_store.history_dir_of(chat_dir)
    if not history_dir.exists() and not history_dir.is_symlink():
        print("removed: 0 (no store)")
        return EXIT_OK
    if not chat_history_store.check_private_dir(history_dir):
        raise PermissionError("history dir is not a private directory we own")
    with chat_history_store.history_write_lock(chat_dir):
        moved = chat_history_store.remove_imported(chat_dir)
    print("removed: %d%s" % ((1, " (moved to history/%s)" % moved.name) if moved else (0, " (no store)")))
    return EXIT_OK


def remove_or_fail(chat_dir: Path) -> int:
    try:
        return run_remove(chat_dir)
    except (OSError, chat_history_store.HistoryLockTimeout) as failure:
        print("error: remove failed (%s)" % type(failure).__name__, file=sys.stderr)
        return EXIT_FAILURE


def print_counts(counts: "collections.Counter") -> None:
    for key in sorted(counts):
        print("%s: %d" % (key, counts[key]))


def run_import(chat_dir: Path, entries: List[Dict], dry_run: bool, counts: "collections.Counter") -> int:
    if dry_run:
        existing, dropped = chat_history_store.read_imported_counted(chat_dir)
        counts["existing_invalid_dropped"] += dropped
        merged = merge_with_store(existing, entries, counts)
        counts["store_entries"] = len(merged)
        counts["store_bytes_estimate"] = len(chat_history_store.encode_store(merged))
        print("dry run: nothing written")
        return EXIT_OK
    chat_history_store.ensure_history_dir(chat_dir)
    with chat_history_store.history_write_lock(chat_dir):
        existing, dropped = chat_history_store.read_imported_counted(chat_dir)
        counts["existing_invalid_dropped"] += dropped
        merged = merge_with_store(existing, entries, counts)
        counts["store_bytes"] = chat_history_store.write_imported(chat_dir, merged)
        counts["store_entries"] = len(merged)
    return EXIT_OK


def resolve_settings(args, config: Dict) -> Tuple[datetime.tzinfo, str, str]:
    zone = resolve_zone(args.timezone or configured_string(config, "timezone") or DEFAULT_TIMEZONE)
    owner = args.owner_name or configured_string(config, "user_name")
    agent = args.agent_name or configured_string(config, "agent_name")
    if not owner or not agent:
        raise BadArguments("--owner-name and --agent-name are required (not found in landline.json)")
    if owner == agent:
        raise BadArguments("--owner-name and --agent-name must differ")
    return zone, owner, agent


def main(argv: Optional[List[str]] = None) -> int:
    args = build_argument_parser().parse_args(argv)
    counts: "collections.Counter" = collections.Counter()
    try:
        chat_dir = resolve_chat_dir(args.chat_dir)
        if args.remove:
            return remove_or_fail(chat_dir)
        if not args.transcripts:
            raise BadArguments("give at least one --transcripts path")
        workspace = Path(args.workspace or os.environ.get("MINERU_HOME") or "~/.mineru").expanduser()
        zone, owner, agent = resolve_settings(args, read_landline_config(workspace))
        before_ts = parse_before(args.before, zone)
        paths = transcript_paths(args.transcripts, counts)
    except BadArguments as bad:
        print("error: %s" % bad, file=sys.stderr)
        return EXIT_BAD_ARGS
    try:
        entries = parse_all(paths, owner, agent, zone, before_ts, counts)
        entries = drop_web_duplicates(entries, chat_dir, counts)
        status = run_import(chat_dir, entries, args.dry_run, counts)
    except (OSError, ValueError, chat_history_store.HistoryLockTimeout) as failure:
        print("error: import failed (%s); nothing written" % type(failure).__name__, file=sys.stderr)
        for planned_key in WRITE_RESULT_KEYS:   # these describe a write that did not happen
            counts.pop(planned_key, None)
        print_counts(counts)
        return EXIT_FAILURE
    print_counts(counts)
    return status


if __name__ == "__main__":
    sys.exit(main())
