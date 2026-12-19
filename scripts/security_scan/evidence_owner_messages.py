"""Owner-word evidence: messages the owner sent, from the daemon's own ledger or Claude Code's transcripts.

Python 3.9 compatible (see config.py). Plain rules, no model judgment.

Two sources, and only one is CORROBORATED:
  - The owner-message ledger (`<workspace>/cache/owner-message-ledger/owner-messages__date=*.jsonl`),
    written by the Telegram daemon itself at receipt, only for allowlisted chats, with the
    Telegram message id. Off unless the daemon's `owner_message_ledger_enabled` is set. When the
    folder exists, transcript Telegram turns are ignored and the ledger is the Telegram source.
  - Claude Code session transcripts (`<projects>/<project>/<session>.jsonl`, never `subagents/`),
    always UNCORROBORATED: an assistant session can produce a turn of the same shape (a restart
    continuation, a headless `claude -p` run, keystrokes into a terminal session).
Only corroborated owner word may ever help a finding reach `explained`.

Transcript rules (every field must match exactly; fail closed). Always required: `type: user`,
`isSidechain: false`, not meta, no tool result, `userType: external`, string content not starting
with `<`. Then either:
  - Telegram relayed by the daemon: `entrypoint: sdk-cli`, `promptSource: sdk`, `turnOrigin: sdk`, and
    the content STARTS with the daemon's stamp `[YYYY-MM-DD HH:MM TZ]` (or `[message 1] [...]`). The
    daemon puts injected reports BEFORE the owner's text and does not escape report bodies, so a body
    can hold a fake stamp: a report-prefixed turn counts only through its LAST `</injected-report>` +
    blank line + stamp, and only when nothing after that stamp contains a report tag. Session-history
    prefixes and unstamped turns are skipped whole.
  - Typed in a terminal session: `entrypoint: cli`, `turnOrigin: human`, `promptSource: typed|queued`.

Forgeability (stated in the output): any program running as this user can also append to the
ledger. This is evidence, never proof. Messages that look like they hold a secret or a personal
number are skipped whole, and only a short excerpt around the matched words is ever kept.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from security_scan.evidence_git_history import Deadline
from security_scan.evidence_git_objects import GitReadError, local_kind, read_regular_file
from security_scan.intent_evidence_text import holds_secret

TELEGRAM_STAMP = re.compile(r"\A(?:\[message 1\] )?\[\d{4}-\d{2}-\d{2} \d{2}:\d{2} [A-Z]{2,5}\]\n")
REPORT_PREFIX_START = "[Reports delivered to "
REPORT_CLOSE_THEN_GAP = "</injected-report>\n\n"
ISO_UTC = re.compile(r"\A(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?Z\Z")
QUICK_FILTER_TELEGRAM = '"promptSource":"sdk"'
QUICK_FILTER_TERMINAL = '"turnOrigin":"human"'
MAX_TRANSCRIPT_FILES = 200
MAX_TRANSCRIPT_TOTAL_BYTES = 400 * 1024 * 1024
MAX_TRANSCRIPT_LINE_BYTES = 256 * 1024
MAX_MESSAGE_CHARS = 4000
CHANNEL_TELEGRAM = "Telegram, per a Claude Code transcript (uncorroborated)"
CHANNEL_TERMINAL = "typed in a terminal session, per a Claude Code transcript (uncorroborated)"
CHANNEL_LEDGER = "Telegram, recorded by the daemon at receipt"
LEDGER_NAME_PREFIX = "owner-messages__date="
MAX_LEDGER_FILE_BYTES = 16 * 1024 * 1024
MAX_LEDGER_FILES = 40
INJECTED_MARKERS = ("<injected-report", "[Reports delivered to")


@dataclass
class OwnerMessage:
    """One message from the owner (text stays in memory; only excerpts are written)."""

    received_at: float
    channel: str
    text: str
    corroborated: bool = False


def parse_utc_timestamp(text: object) -> Optional[float]:
    """Epoch seconds from `YYYY-MM-DDTHH:MM:SS[.fff]Z`, else None."""
    match = ISO_UTC.match(text) if isinstance(text, str) else None
    if not match:
        return None
    parts = [int(group) for group in match.groups()]
    return datetime(parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], tzinfo=timezone.utc).timestamp()


def telegram_owner_segment(content: str) -> Optional[str]:
    """The owner's own text in a daemon-relayed turn, or None (rules in the module docstring)."""
    stamp = TELEGRAM_STAMP.match(content)
    if stamp:
        return content[stamp.end():]
    if not content.startswith(REPORT_PREFIX_START):
        return None
    cut = content.rfind(REPORT_CLOSE_THEN_GAP)
    if cut == -1:
        return None
    segment = content[cut + len(REPORT_CLOSE_THEN_GAP):]
    stamp = TELEGRAM_STAMP.match(segment)
    if not stamp or "injected-report" in segment:
        return None
    return segment[stamp.end():]


def owner_text_from_entry(entry: dict) -> Optional[Tuple[str, str]]:
    """(channel, text) when a transcript line is a genuine owner turn under the rules above, else None."""
    if entry.get("type") != "user" or entry.get("isSidechain") is not False or entry.get("isMeta"):
        return None
    if "toolUseResult" in entry or entry.get("userType") != "external":
        return None
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or message.get("role") != "user":
        return None
    if (entry.get("entrypoint") == "sdk-cli" and entry.get("promptSource") == "sdk"
            and entry.get("turnOrigin") == "sdk"):
        text = telegram_owner_segment(content)
        if text is None:
            return None
        channel = CHANNEL_TELEGRAM
    elif (entry.get("entrypoint") == "cli" and entry.get("turnOrigin") == "human"
          and entry.get("promptSource") in ("typed", "queued")):
        text = content
        channel = CHANNEL_TERMINAL
    else:
        return None
    if text.lstrip().startswith("<") or any(marker in text for marker in INJECTED_MARKERS):
        return None
    return channel, text[:MAX_MESSAGE_CHARS]


def transcript_files(projects_dir: Path, since: float, deadline: Deadline) -> List[Path]:
    """Top-level session files modified since `since`, newest first, bounded in count and bytes."""
    if local_kind(projects_dir) != "dir":
        return []
    candidates = []  # type: List[Tuple[float, int, Path]]
    for project in projects_dir.iterdir():
        deadline.check()
        if local_kind(project) != "dir":
            continue
        for path in project.iterdir():
            if path.suffix != ".jsonl" or local_kind(path) != "file":
                continue
            try:
                status = os.lstat(str(path))
            except OSError:
                continue
            if status.st_mtime >= since:
                candidates.append((status.st_mtime, status.st_size, path))
    candidates.sort(reverse=True)
    chosen = []  # type: List[Path]
    total = 0
    for _mtime, size, path in candidates[:MAX_TRANSCRIPT_FILES]:
        if total + size > MAX_TRANSCRIPT_TOTAL_BYTES:
            break
        total += size
        chosen.append(path)
    return chosen


def load_ledger_messages(ledger_dir: Path, since: float, until: float, deadline: Deadline) -> List[OwnerMessage]:
    """Corroborated owner messages from the daemon's ledger in [since, until] (malformed lines skipped)."""
    messages = []  # type: List[OwnerMessage]
    since_date = datetime.fromtimestamp(since - 24 * 3600).strftime("%Y-%m-%d")
    names = sorted(name for name in os.listdir(str(ledger_dir))
                   if name.startswith(LEDGER_NAME_PREFIX) and name.endswith(".jsonl")
                   and name[len(LEDGER_NAME_PREFIX):][:10] >= since_date)[-MAX_LEDGER_FILES:]
    for name in names:
        deadline.check()
        path = ledger_dir / name
        if local_kind(path) != "file":
            continue
        try:
            lines = read_regular_file(path, MAX_LEDGER_FILE_BYTES).decode("utf-8", "replace").splitlines()
        except (GitReadError, OSError):
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict) or not isinstance(record.get("text"), str):
                continue
            if not isinstance(record.get("message_id"), int) or not isinstance(record.get("chat_id"), int):
                continue
            received_at = parse_utc_timestamp(record.get("received_at"))
            if received_at is None or not since <= received_at <= until:
                continue
            messages.append(OwnerMessage(received_at=received_at, channel=CHANNEL_LEDGER,
                                         text=record["text"][:MAX_MESSAGE_CHARS], corroborated=True))
    return messages


def load_owner_messages(projects_dir: Path, since: float, until: float, deadline: Deadline,
                        ledger_dir: Optional[Path] = None) -> Tuple[List[OwnerMessage], List[str]]:
    """Owner messages received in [since, until], deduplicated, oldest first; plus notes on what was used.

    With a ledger folder present, Telegram comes only from the ledger; transcripts still give terminal turns.
    """
    messages = []  # type: List[OwnerMessage]
    seen = set()  # type: set
    notes = []  # type: List[str]
    use_ledger = ledger_dir is not None and local_kind(ledger_dir) == "dir"
    if use_ledger:
        messages += load_ledger_messages(ledger_dir, since, until, deadline)
        notes.append("%d message(s) from the daemon's owner-message ledger" % len(messages))
    files = transcript_files(projects_dir, since, deadline)
    for path in files:
        deadline.check()
        try:
            descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        with os.fdopen(descriptor, "rb") as handle:
            for raw_line in handle:
                if len(raw_line) > MAX_TRANSCRIPT_LINE_BYTES:
                    continue
                line = raw_line.decode("utf-8", "replace")
                if '"type":"user"' not in line or (QUICK_FILTER_TELEGRAM not in line and QUICK_FILTER_TERMINAL not in line):
                    continue
                deadline.check()
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(entry, dict):
                    continue
                owner = owner_text_from_entry(entry)
                received_at = parse_utc_timestamp(entry.get("timestamp"))
                if owner is None or received_at is None or not since <= received_at <= until:
                    continue
                if use_ledger and owner[0] == CHANNEL_TELEGRAM:
                    continue
                key = (int(received_at), owner[1])
                if key in seen:
                    continue
                seen.add(key)
                messages.append(OwnerMessage(received_at=received_at, channel=owner[0], text=owner[1]))
    messages.sort(key=lambda message: message.received_at)
    notes.append("%d owner message(s) in total, transcripts read: %d session file(s)%s" % (
        len(messages), len(files), "" if use_ledger else "; no owner-message ledger, so none is corroborated"))
    return messages, notes


def word_pattern(term: str) -> "re.Pattern":
    """Case-insensitive whole-word match for a term (letters, digits, and . _ @ + - inside)."""
    return re.compile(r"(?i)(?<![\w@.+-])" + re.escape(term) + r"(?![\w@+-])")


# Explicit go-ahead phrases only; a bare "ok" or "yes" is too common to count.
APPROVAL_WORDS = re.compile(
    r"(?i)\b(go ahead|go for it|(?:go )?(?:do|ship|merge|push|build|fix|install|upgrade|update|apply|activate|run) it|"
    r"approved?|i approve|activate|proceed|sounds good, do)\b")
EXCERPT_CHARS = 160
# Anywhere in the sentence, any of these means it is not a plain go-ahead for the named thing.
NOT_A_GO_AHEAD = re.compile(
    r"(?i)\b(not|no|never|don't|do not|doesn't|didn't|cannot|can't|won't|shouldn't|without|except|but|besides|"
    r"other than|instead|look into|roll ?back)\b"
    r"|\b(stop|cancel|hold|wait|undo|revert|delet|remov|uninstall|block|disabl|kill|check|investigat|inspect|"
    r"verif|ask|quarantin|purg|wip)\w*")
QUESTION_OPENING = re.compile(
    r"(?i)\A\W*(should|shall|can|could|would|will|do|does|did|is|are|was|were|have|has|may|might|must|what|why|"
    r"how|when|where|who|which|whether)\b")
# A sentence ends at . ! ? (or full-width forms) followed by whitespace or the end, or at a line break;
# a dot inside a name such as `evil.sh` does not end it.
SENTENCE_END = re.compile(r"[.!?\u3002\uff01\uff1f](?=\s|\Z)|\n")
APOSTROPHES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})


def sentence_bounds(text: str, position: int) -> Tuple[int, int]:
    """[start, end) of the sentence holding `position` (end includes its closing mark)."""
    start = 0
    for match in SENTENCE_END.finditer(text, 0, position):
        start = match.end()
    following = SENTENCE_END.search(text, position)
    return start, (following.end() if following else len(text))


def is_go_ahead_for(text: str, name_start: int, name_end: int) -> bool:
    """True only for a plain go-ahead about the named thing (rules above; conservative on purpose)."""
    normalized = text.translate(APOSTROPHES)
    start, end = sentence_bounds(normalized, name_start)
    sentence = normalized[start:end]
    if "?" in sentence or "\uff1f" in sentence or QUESTION_OPENING.match(sentence) or NOT_A_GO_AHEAD.search(sentence):
        return False
    name_span = (name_start - start, name_end - start)
    return any(not (approval.start() < name_span[1] and name_span[0] < approval.end())
               for approval in APPROVAL_WORDS.finditer(sentence))


def excerpt_around(text: str, start: int, end: int) -> str:
    """The sentence (or a 160-char window) holding text[start:end]."""
    sentence_start = max(text.rfind(mark, 0, start) for mark in (". ", "? ", "! ", "\n")) + 1
    sentence_ends = [index for index in (text.find(mark, end) for mark in (". ", "? ", "! ", "\n")) if index != -1]
    sentence_end = min(sentence_ends) + 1 if sentence_ends else len(text)
    excerpt = text[max(0, sentence_start):sentence_end].strip()
    if len(excerpt) > EXCERPT_CHARS:
        middle = max(0, start - sentence_start - EXCERPT_CHARS // 2)
        excerpt = excerpt[middle:middle + EXCERPT_CHARS].strip()
    return excerpt


@dataclass
class OwnerWordMatch:
    """An owner message near a change: `specific` names the changed thing, else it is a general go-ahead."""

    message: OwnerMessage
    specific: bool
    excerpt: str
    approves: bool = False


def owner_word_for(messages: List[OwnerMessage], terms: List[str], change_time: float, lookback_seconds: float,
                   general_lookback_seconds: float, skew_seconds: float) -> Tuple[List[OwnerWordMatch], int]:
    """Best owner messages before a change (specific first, then nearest), plus how many were skipped as secrets.

    Args:
        messages: owner messages, oldest first.
        terms: words that name the changed thing (file name, repository, formula, skill).
        change_time: when the change landed (epoch seconds).
        lookback_seconds: how far before the change a message naming the thing may be.
        general_lookback_seconds: the same for a general go-ahead (0 = never count one).
        skew_seconds: tolerance for a message stamped just after a coarse change time.
    """
    patterns = [word_pattern(term) for term in terms]
    matches = []  # type: List[OwnerWordMatch]
    skipped = 0
    for message in messages:
        if not change_time - lookback_seconds <= message.received_at <= change_time + skew_seconds:
            continue
        found = next((match for pattern in patterns for match in [pattern.search(message.text)] if match), None)
        recent = message.received_at >= change_time - general_lookback_seconds
        approval = APPROVAL_WORDS.search(message.text) if recent and general_lookback_seconds > 0 else None
        if found is None and approval is None:
            continue
        if holds_secret(message.text):
            skipped += 1
            continue
        chosen = found or approval
        matches.append(OwnerWordMatch(message=message, specific=found is not None,
                                      excerpt=excerpt_around(message.text, chosen.start(), chosen.end()),
                                      approves=found is not None and is_go_ahead_for(message.text, found.start(), found.end())))
    matches.sort(key=lambda match: (not match.specific, change_time - match.message.received_at))
    return matches[:2], skipped
