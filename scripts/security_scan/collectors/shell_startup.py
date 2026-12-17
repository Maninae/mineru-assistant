"""Collector: shell startup files and the lines in them that run downloaded code.

Python 3.9 compatible (see config.py).

- One item per existing startup file: facts = sha256 (mtime is info only).
- One extra item per line that pipes a download into a shell or evals remote
  content (`curl ... | sh`, `eval "$(curl ...)"`, `source <(wget ...)`); new ones are `high`.
"""

import re
from typing import List

from security_scan.bounded_io import display_path, read_text_in_process, sha256_of_file
from security_scan.config import HOME
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item, short_hash

SHELL_STARTUP_FILE_NAMES = (
    ".zshrc", ".zprofile", ".zshenv", ".zlogin", ".bash_profile", ".bashrc", ".profile",
)
DOWNLOAD_TOOL = r"(curl|wget|fetch)\b"
REMOTE_EXECUTION_PATTERNS = (
    re.compile(DOWNLOAD_TOOL + r"[^|#\n]*\|\s*(sudo\s+)?(ba|z|k|da)?sh\b"),
    re.compile(DOWNLOAD_TOOL + r"[^|#\n]*\|\s*(sudo\s+)?(python3?|perl|ruby|node|osascript)\b"),
    re.compile(r"\beval\s+[\"']?\$\(\s*" + DOWNLOAD_TOOL),
    re.compile(r"\b(source|\.)\s+<\(\s*" + DOWNLOAD_TOOL),
    re.compile(r"base64\s+(-d|--decode|-D)\b[^#\n]*\|\s*(ba|z)?sh\b"),
)


def remote_execution_lines(text: str) -> List[str]:
    """Lines that fetch remote content and execute it (comments ignored)."""
    hits = []  # type: List[str]
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if any(pattern.search(stripped) for pattern in REMOTE_EXECUTION_PATTERNS):
            hits.append(stripped)
    return hits


def collect(context: MachineContext) -> CollectorResult:
    """Hash every shell startup file and list its remote-execution lines."""
    result = CollectorResult()
    for name in SHELL_STARTUP_FILE_NAMES:
        path = context.home / name
        if not path.is_file():
            continue
        try:
            digest = sha256_of_file(path)
            text = read_text_in_process(path)
            modified = int(path.stat().st_mtime)
        except OSError as read_error:
            result.errors.append("cannot read %s: %s" % (display_path(path), read_error))
            result.failed_sources.append(name)
            continue
        result.items.append(make_item(
            "file|%s" % name, name, facts={"sha256": digest}, info={"mtime": modified}, alert_high=True))
        for line in remote_execution_lines(text):
            result.items.append(make_item(
                "remote-exec-line|%s|%s" % (name, short_hash(line)), name,
                facts={"line": line[:300]}, alert_high=True))
    return result
