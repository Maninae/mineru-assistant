"""The Telegram message the TRIGGER sends after the agent step: the agent's text, sanitized and capped.

Python 3.9 compatible (see config.py). The agent never calls the delivery script; it only writes
`cache/security-scan/telegram/security-scan-telegram-<date>.md`, and only after the write guard
passes does the trigger send it. Each line goes through untrusted_text (no control or invisible
characters, no backticks, no leading Markdown heading or quote marker), blank runs collapse, and
the whole message is capped.

- No live links: Markdown links flatten to `text (target)`, `[ ] < >` are dropped, and every URL
  scheme and host name is defanged (`hxxps[:]//evil[.]example`), because Telegram auto-links bare
  domains even in plain text. The trigger sends the result with no parse mode (deliver --plain-file).
"""

import re
from pathlib import Path
from typing import List, Optional

from security_scan.untrusted_text import clean_untrusted

MAX_MESSAGE_LINES = 20
MAX_LINE_CHARS = 400
MAX_MESSAGE_CHARS = 3500
TRUNCATION_NOTE = "(message shortened; see the brief)"

MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\(([^)]*)\)")
LINK_SYNTAX_CHARACTERS = re.compile(r"[\[\]<>]")
HTTP_SCHEME = re.compile(r"(?i)\bht(tps?)(?=:)")
# A dotted name whose last label starts with a letter (evil.example, t.me, a@b.com); not 1.2.3.
HOST_LIKE_NAME = re.compile(r"(?i)\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z][a-z0-9-]{1,62}\b")


def telegram_text_path(mineru_home: Path, today: str) -> Path:
    """Where the agent writes today's message."""
    return mineru_home / "cache" / "security-scan" / "telegram" / ("security-scan-telegram-%s.md" % today)


def without_links(line: str) -> str:
    """The line with Markdown links flattened and every URL and host name defanged."""
    line = MARKDOWN_LINK.sub(lambda match: "%s (%s)" % (match.group(1), match.group(2)), line)
    line = LINK_SYNTAX_CHARACTERS.sub("", line)
    line = HTTP_SCHEME.sub(lambda match: "hx" + match.group(1).replace("t", "x", 1), line)
    line = line.replace("://", "[:]//")
    return HOST_LIKE_NAME.sub(lambda match: match.group(0).replace(".", "[.]"), line)


def sanitized_message(raw_text: str) -> Optional[str]:
    """Cleaned, capped message text, or None when nothing remains."""
    lines = []  # type: List[str]
    for raw_line in raw_text.splitlines():
        line = without_links(clean_untrusted(raw_line, MAX_LINE_CHARS).lstrip("#> ")).strip()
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
