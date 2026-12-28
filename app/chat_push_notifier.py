"""Web Push for chat replies while the owner is away (contract 9).

One daemon thread follows the chat event log from its CURRENT end (history never
pushes). It remembers the last `bubble_final` body per turn; on that turn's
`turn_end`, when no client reported `visible: true` in the presence window, it
sends one push: body = a plain-text preview of the turn's last bubble (markdown
stripped, whitespace collapsed, at most PREVIEW_MAX_CHARS with an ellipsis), url
`#chat`, tag `chat`. The owner chose this short lock-screen preview. A standalone
`media` event (a script's photo or video, `turn_id` null) pushes too: its caption
preview, else "Sent a photo" / "Sent a video". Events mirrored from Telegram
(origin `telegram`) never push and never feed a turn's preview (the owner already
saw them on Telegram, and a web turn sharing their turn id must not push their text).

- Sending spawns `scripts/push_send.py` the way `deliver-output.py` does
  (`/usr/bin/python3`, the whole ambient env) with the body on STDIN
  (`--body-stdin`), so reply text never reaches argv or `ps`.
- Logs carry counts and outcomes only: never previews, titles, or endpoints.
- Started by server.main only when chat is allowed (gate on, or off by config). Each tick also
  refreshes the shared log head (`chat_log_head`), keeping the lock state current.

Python 3.9, stdlib only.
"""

import collections
import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional

import chat_log_head
import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from chat_presence import ChatPresenceTracker
from config import APP_DIR, STATIC_DIR
from lib import chat_event_log

logger = logging.getLogger(__name__)

PUSH_SEND_SCRIPT = APP_DIR.parent / "scripts" / "push_send.py"
PUSH_INTERPRETER = "/usr/bin/python3"
PUSH_SEND_TIMEOUT_SECONDS = 30
PUSH_URL = "#chat"
PUSH_TAG = "chat"
PREVIEW_MAX_CHARS = 140
PREVIEW_ELLIPSIS = "\u2026"
PREVIEW_FALLBACK = "New reply"
FALLBACK_TITLE = "Chat"
NOTIFIER_POLL_SECONDS = 0.5
NOTIFIER_ERROR_BACKOFF_SECONDS = 30.0
# Open turns remembered at once (a turn whose end never arrives must not grow memory).
MAX_OPEN_TURNS = 64
# Events copied into the log from another transport: never pushed, never a preview.
MIRRORED_ORIGINS = frozenset({"telegram"})

# Only PREVIEW_MAX_CHARS survive, so never scan more than this much markdown: the
# strip below is linear in its input and this cap bounds the input (a reply can be
# up to the event cap, 512 KiB).
PREVIEW_SCAN_MAX_CHARS = 2000

# Per-line patterns only: none can cross a newline, so cost is bounded by line length.
INLINE_STRIP_RULES = [
    (re.compile(r"!\[([^\]\n]*)\]\([^)\n]*\)"), r"\1"),   # images -> alt text
    (re.compile(r"\[([^\]\n]*)\]\([^)\n]*\)"), r"\1"),    # links -> link text
    (re.compile(r"<[^>\n]+>"), ""),                           # inline HTML tags
    (re.compile(r"\|"), " "),                                 # table cell pipes
    (re.compile(r"\*\*|__|\*|_|~~|`"), ""),                    # emphasis, strike, inline code ticks
]
LINE_PREFIX_PATTERN = re.compile(r"[ \t]{0,3}(?:#{1,6}|>+|[-*+]|\d{1,9}[.)])[ \t]+")
TABLE_SEPARATOR_CHARS = frozenset("|:- \t")
RULE_LINE_CHARS = ({"-"}, {"*"}, {"_"})


def is_dropped_markdown_line(stripped_line: str) -> bool:
    """Code fence markers, table separator rows and horizontal rules carry no preview text."""
    if stripped_line.startswith("```"):
        return True
    if "---" in stripped_line and set(stripped_line) <= TABLE_SEPARATOR_CHARS:
        return True
    compact = stripped_line.replace(" ", "").replace("\t", "")
    return len(compact) >= 3 and set(compact) in RULE_LINE_CHARS


def markdown_to_preview(markdown_text: str) -> str:
    """Plain one-line preview: markdown stripped, whitespace collapsed, capped with an ellipsis.

    Linear time: the input is cut to PREVIEW_SCAN_MAX_CHARS first and every rule works
    within one line (no pattern that can backtrack across a run of blank lines).
    """
    kept_words: List[str] = []
    for line in markdown_text[:PREVIEW_SCAN_MAX_CHARS].split("\n"):
        stripped_line = line.strip()
        if not stripped_line or is_dropped_markdown_line(stripped_line):
            continue
        prefix_match = LINE_PREFIX_PATTERN.match(line)
        if prefix_match:
            line = line[prefix_match.end():]
        for pattern, replacement in INLINE_STRIP_RULES:
            line = pattern.sub(replacement, line)
        kept_words.extend(line.split())
    plain = " ".join(kept_words)
    if not plain:
        return PREVIEW_FALLBACK
    if len(plain) <= PREVIEW_MAX_CHARS:
        return plain
    return plain[: PREVIEW_MAX_CHARS - len(PREVIEW_ELLIPSIS)].rstrip() + PREVIEW_ELLIPSIS


MEDIA_FALLBACK_BODIES = {"photo": "Sent a photo", "video": "Sent a video"}


def media_preview(event: Dict) -> str:
    """A standalone `media` event's push body: its caption preview, else "Sent a photo" / "Sent a video"."""
    caption = event.get("body")
    if isinstance(caption, str) and caption.strip():
        preview = markdown_to_preview(caption)
        if preview != PREVIEW_FALLBACK:
            return preview
    meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
    return MEDIA_FALLBACK_BODIES.get(meta.get("kind"), MEDIA_FALLBACK_BODIES["photo"])


def resolve_push_title(configured_title: str, manifest_path: Path = STATIC_DIR / "manifest.webmanifest") -> str:
    """MINERU_CHAT_PUSH_TITLE, else the manifest's short_name, else a generic word."""
    if configured_title:
        return configured_title
    try:
        short_name = json.loads(manifest_path.read_text(encoding="utf-8")).get("short_name")
    except (OSError, ValueError, AttributeError):
        short_name = None
    return short_name if isinstance(short_name, str) and short_name.strip() else FALLBACK_TITLE


def spawn_push_send(title: str, body: str) -> bool:
    """Run push_send.py with the body on stdin; True when it exited 0. Never raises."""
    argv = [PUSH_INTERPRETER, str(PUSH_SEND_SCRIPT), "--title", title, "--body-stdin",
            "--url", PUSH_URL, "--tag", PUSH_TAG]
    try:
        completed = subprocess.run(
            argv, input=body.encode("utf-8"), timeout=PUSH_SEND_TIMEOUT_SECONDS,
            check=False, capture_output=True, env={**os.environ},
        )
    except Exception as spawn_error:
        logger.warning("chat push: push_send failed to run (%s)", type(spawn_error).__name__)
        return False
    return completed.returncode == 0


class ChatPushNotifier:
    """Turns `turn_end` events into at most one push each, when the owner is away."""

    def __init__(self, chat_dir: Path, presence: ChatPresenceTracker, title: str,
                 send_push: Callable[[str, str], bool] = spawn_push_send) -> None:
        self.chat_dir = chat_dir
        self.presence = presence
        self.title = title
        self.send_push = send_push
        self.last_bubble_by_turn: "collections.OrderedDict[str, str]" = collections.OrderedDict()
        self.follower: Optional[chat_event_log.EventLogFollower] = None
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.sent_count = 0
        self.failed_count = 0

    def start_following_from_end(self) -> None:
        """Begin after the log's current last seq, so nothing already written can push."""
        head = chat_log_head.head_for(self.chat_dir)
        head.refresh()
        self.follower = chat_event_log.EventLogFollower(self.chat_dir, head.last_seq)

    def push_unless_present(self, body: str) -> None:
        if self.presence.is_owner_present():
            return
        if self.send_push(self.title, body):
            self.sent_count += 1
        else:
            self.failed_count += 1
        logger.info("chat push: %d sent, %d failed so far", self.sent_count, self.failed_count)

    def observe(self, event: Dict) -> None:
        """Feed one log event; sends a push on a qualifying turn_end or standalone media event."""
        if event.get("origin") in MIRRORED_ORIGINS:
            return
        event_type = event.get("type")
        turn_id = event.get("turn_id")
        if event_type == "media" and turn_id is None:
            self.push_unless_present(media_preview(event))
            return
        if not isinstance(turn_id, str):
            return
        if event_type == "bubble_final" and isinstance(event.get("body"), str):
            self.last_bubble_by_turn[turn_id] = event["body"]
            self.last_bubble_by_turn.move_to_end(turn_id)
            while len(self.last_bubble_by_turn) > MAX_OPEN_TURNS:
                self.last_bubble_by_turn.popitem(last=False)
        elif event_type == "turn_end":
            last_bubble = self.last_bubble_by_turn.pop(turn_id, None)
            if last_bubble is None:
                return
            self.push_unless_present(markdown_to_preview(last_bubble))

    def poll_once(self) -> List[Dict]:
        """Read and observe whatever is new; returns the events (tests)."""
        if self.follower is None:
            self.start_following_from_end()
        events = self.follower.poll()
        for event in events:
            self.observe(event)
        return events

    def run_forever(self) -> None:
        """Thread body: poll until stopped; filesystem errors back off instead of spinning."""
        while not self.stop_event.is_set():
            try:
                self.poll_once()
                chat_log_head.head_for(self.chat_dir).refresh()
                wait_seconds = NOTIFIER_POLL_SECONDS
            except Exception as poll_error:
                logger.warning("chat push: log read failed (%s)", type(poll_error).__name__)
                wait_seconds = NOTIFIER_ERROR_BACKOFF_SECONDS
            self.stop_event.wait(wait_seconds)

    def start(self) -> None:
        """Snapshot the log end synchronously, then follow it on a daemon thread."""
        try:
            self.start_following_from_end()
        except OSError as start_error:
            logger.warning("chat push: log unreadable at start (%s); will retry", type(start_error).__name__)
        self.thread = threading.Thread(target=self.run_forever, name="chat-push-notifier", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=5)


def start_chat_push_notifier(chat_dir: Optional[Path], presence: ChatPresenceTracker,
                             configured_title: str) -> Optional[ChatPushNotifier]:
    """server.main hook: start the notifier (chat allowed, chat dir configured), else None."""
    if chat_dir is None:
        return None
    notifier = ChatPushNotifier(chat_dir, presence, resolve_push_title(configured_title))
    notifier.start()
    logger.info("chat push notifier started")
    return notifier

