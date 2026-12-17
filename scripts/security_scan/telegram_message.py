"""The Telegram message the TRIGGER sends after the agent step: the agent's text, sanitized and capped.

Python 3.9 compatible (see config.py). The agent never calls the delivery script; it only writes
`cache/security-scan/telegram/security-scan-telegram-<date>.md`, and only after the write guard
passes does the trigger send it. Each line goes through untrusted_text (no control or invisible
characters, no backticks, no leading Markdown heading or quote marker), blank runs collapse, and
the whole message is capped.
"""

from pathlib import Path
from typing import List, Optional

from security_scan.untrusted_text import clean_untrusted

MAX_MESSAGE_LINES = 20
MAX_LINE_CHARS = 400
MAX_MESSAGE_CHARS = 3500
TRUNCATION_NOTE = "(message shortened; see the brief)"


def telegram_text_path(mineru_home: Path, today: str) -> Path:
    """Where the agent writes today's message."""
    return mineru_home / "cache" / "security-scan" / "telegram" / ("security-scan-telegram-%s.md" % today)


def sanitized_message(raw_text: str) -> Optional[str]:
    """Cleaned, capped message text, or None when nothing remains."""
    lines = []  # type: List[str]
    for raw_line in raw_text.splitlines():
        line = clean_untrusted(raw_line, MAX_LINE_CHARS).lstrip("#> ").strip()
        if line or (lines and lines[-1]):
            lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    if not lines:
        return None
    if len(lines) > MAX_MESSAGE_LINES:
        lines = lines[:MAX_MESSAGE_LINES] + [TRUNCATION_NOTE]
    message = "\n".join(lines)
    if len(message) > MAX_MESSAGE_CHARS:
        message = message[:MAX_MESSAGE_CHARS] + "\n" + TRUNCATION_NOTE
    return message
