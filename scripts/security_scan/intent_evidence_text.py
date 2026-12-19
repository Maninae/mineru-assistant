"""How intent-evidence text is made safe to show: every quoted string goes through here.

Python 3.9 compatible (see config.py). Pure.

Commit subjects, branch names in reflog lines, owner messages, and manifest names can say
anything, including words addressed to the reviewer. Each one is:
  - withheld entirely when the scan's redaction would change it (a token, a `key=value` secret,
    a URL with a query): the line becomes WITHHELD_TEXT, nothing of it is kept;
  - cleaned by untrusted_text (single line, no control or invisible characters, no backticks,
    capped with a hash suffix);
  - stripped of link syntax and defanged (`hxxps[:]//host[.]example`), as the Telegram text is;
  - stripped of a leading heading or quote marker.
The suggested approve note is built only from the `approve` alphabet (letters, digits, spaces,
`.`, `,`, `-`) and checked with untrusted_text.is_safe_note; anything else drops out.
"""

import re
import time
from typing import List, Optional, Tuple

from security_scan.evidence_git_objects import Commit
from security_scan.redaction import HEADER_VALUE, redact_text
from security_scan.telegram_message import without_links
from security_scan.untrusted_text import clean_untrusted, is_safe_note

WITHHELD_TEXT = "(withheld: looked like it held a secret)"
SUBJECT_CHARS = 120
EXCERPT_CHARS = 160
NOTE_MAX_CHARS = 150
NOTE_UNSAFE = re.compile(r"[^A-Za-z0-9 .,-]+")


# `name: value` where the value is one plain word, e.g. a commit subject "/secret: store a number".
PLAIN_WORD_VALUE = re.compile(r"[A-Za-z][A-Za-z-]{0,24}")
PASSWORD_NAME = re.compile(r"(?i)pass|pwd")


def holds_secret(text: str) -> bool:
    """True when the scan's redaction would change the text.

    One relaxation for prose: a `name: value` pair whose value is a single plain word and whose
    name is not password-like is ignored (redaction treats "secret: store" as a header). Tokens,
    URLs with credentials or a query, bearer values, `KEY=value`, flags, and quoted pairs still count.
    """
    relaxed = HEADER_VALUE.sub(lambda match: "" if (PLAIN_WORD_VALUE.fullmatch(match.group(4))
                                                    and not PASSWORD_NAME.search(match.group(1))) else match.group(0), text)
    return redact_text(relaxed) != relaxed


def quoted_free_text(text: str, limit: int) -> str:
    """Free text from a commit, message, log, or manifest, safe to quote as inert data."""
    if holds_secret(text):
        return WITHHELD_TEXT
    return without_links(clean_untrusted(text, limit)).lstrip("#> ").strip()


def plain_lines(lines: List[str]) -> List[str]:
    """Lines this step composed itself around scanned names (paths, repository names): cleaned, not defanged."""
    return [clean_untrusted(line, 300) for line in lines]


def local_minute(epoch: float) -> str:
    """`YYYY-MM-DD HH:MM` in local time."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


def commit_lines(commits: List[Commit]) -> List[dict]:
    """Short hash, committer time, and sanitized subject for each listed commit."""
    return [{"commit": commit.sha[:7], "time": local_minute(commit.committer_time),
             "subject": quoted_free_text(commit.subject, SUBJECT_CHARS)} for commit in commits]


def owner_lines(matches: list) -> List[str]:
    """One line per owner-word match: when, which channel, specific or general, and a short excerpt."""
    lines = []  # type: List[str]
    for match in matches:
        kind = "names the changed thing" if match.specific else "a general go-ahead, does not name it"
        lines.append("%s, %s (%s): %s" % (local_minute(match.message.received_at), match.message.channel, kind,
                                          quoted_free_text(match.excerpt, EXCERPT_CHARS)))
    return lines


def note_words(text: str) -> str:
    """Text reduced to the approve-note alphabet (other characters become spaces)."""
    return " ".join(NOTE_UNSAFE.sub(" ", text).split())


def suggested_note(name: str, note_parts: List[Tuple[str, str, List[str]]], owner_spoke: bool,
                   change_time: float) -> Optional[str]:
    """A ready-to-paste approve note from the evidence (safe alphabet only), or None."""
    pieces = []  # type: List[str]
    for kind, label, commits in note_parts:
        if kind == "commit" and commits:
            pieces.append("matches commits %s in %s" % (" ".join(commits), note_words(label)))
        elif kind == "install":
            pieces.append(note_words(label))
    if owner_spoke:
        pieces.append("owner message before it")
    if not pieces:
        return None
    note = "%s %s, %s" % (note_words(name), ", ".join(pieces), time.strftime("%b %d %Y", time.localtime(change_time)))
    note = note_words(note)[:NOTE_MAX_CHARS].strip(" ,.-")
    return note if is_safe_note(note) else None
