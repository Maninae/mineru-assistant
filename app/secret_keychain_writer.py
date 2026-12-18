"""Write one operator secret into the macOS Keychain without the value ever reaching argv.

The web app's second Keychain function (the first is the passphrase-hash read in unlock_gate.py). It is
write-only and can only create or replace items named `mineru-secret-<name>` under account `mineru`, the
exact shape scripts/store-secret.sh creates and scripts/serve-secret.py reads.

- The value travels on the stdin of `/usr/bin/security -i` (interactive mode reads one command per line),
  never in argv, so `ps` never shows it. `security add-generic-password -w <value>` would.
- The item is created by `/usr/bin/security` itself, so its ACL trusts that binary and
  serve-secret.py's `security find-generic-password -w` reads it without a GUI prompt. (An item created
  through the Security framework from Python would trust python3 instead and prompt on every read.)
- `security`'s stdout/stderr are captured and dropped, never logged or returned: an error message could
  quote the command line. Callers get a bool only.
- Values and notes are printable ASCII on one line (`security -w` prints anything else as hex, which
  serve-secret.py would then text verbatim), so the line-based stdin protocol cannot be split or injected.
  Notes also refuse a backslash: `security` prints such a comment as hex and serve-secret.py drops it.
- `-j` is always passed (empty clears it): `-U` without `-j` would keep a replaced item's old note.

Python 3.9-compatible. Stdlib only.
"""

import logging
import re
import subprocess

logger = logging.getLogger(__name__)

SECURITY_BIN = "/usr/bin/security"
KEYCHAIN_ACCOUNT = "mineru"  # must equal scripts/serve-secret.py KEYCHAIN_ACCOUNT
SECRET_SERVICE_PREFIX = "mineru-secret-"
SECURITY_TIMEOUT_SECONDS = 15
SECRET_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
PRINTABLE_ASCII_PATTERN = re.compile(r"[\x20-\x7e]*")
NOTE_TEXT_PATTERN = re.compile(r"[\x20-\x5b\x5d-\x7e]*")  # printable ASCII minus backslash
MAX_SECRET_VALUE_CHARS = 256
MAX_SECRET_NOTE_CHARS = 200


def quote_for_security_interactive(text: str) -> str:
    """Double-quote one argument for `security -i`'s tokenizer (backslash escapes `\\` and `"`)."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def is_storable_text(text: str, max_chars: int, allow_empty: bool) -> bool:
    """Printable ASCII, one line, within the length cap."""
    if not isinstance(text, str) or len(text) > max_chars:
        return False
    if not text and not allow_empty:
        return False
    return PRINTABLE_ASCII_PATTERN.fullmatch(text) is not None


def is_storable_note(note: str) -> bool:
    """Optional note: printable ASCII without backslash, one line, within the cap."""
    return is_storable_text(note, MAX_SECRET_NOTE_CHARS, allow_empty=True) and NOTE_TEXT_PATTERN.fullmatch(note) is not None


def build_add_command_line(name: str, value: str, note: str) -> str:
    """The single stdin line for `security -i`: add-or-replace (-U) the item, label, comment (always set)."""
    parts = [
        "add-generic-password", "-U",
        "-a", KEYCHAIN_ACCOUNT,
        "-s", quote_for_security_interactive(SECRET_SERVICE_PREFIX + name),
        "-l", quote_for_security_interactive("Mineru secret: " + name),
        "-j", quote_for_security_interactive(note),
        "-w", quote_for_security_interactive(value),
    ]
    return " ".join(parts) + "\n"


def write_secret_to_keychain(name: str, value: str, note: str) -> bool:
    """Create or replace Keychain item `mineru-secret-<name>`. True only on a clean exit.

    Every failure (bad input, timeout, missing binary, non-zero exit) returns False and logs the name and
    a failure class only.
    """
    if SECRET_NAME_PATTERN.fullmatch(name or "") is None:
        logger.warning("secret write refused: invalid name")
        return False
    if not is_storable_text(value, MAX_SECRET_VALUE_CHARS, allow_empty=False):
        logger.warning("secret write refused for %s: value failed validation", name)
        return False
    if not is_storable_note(note):
        logger.warning("secret write refused for %s: note failed validation", name)
        return False
    command_line = build_add_command_line(name, value, note)
    try:
        result = subprocess.run(
            [SECURITY_BIN, "-i"],
            input=command_line,
            capture_output=True,
            text=True,
            timeout=SECURITY_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        logger.warning("secret write for %s: security timed out", name)
        return False
    except OSError as os_error:
        logger.warning("secret write for %s: could not run security (errno %s)", name, os_error.errno)
        return False
    # `security -i` exits 0 even when a command inside it fails; a failed command writes to stderr.
    if result.returncode != 0 or result.stderr.strip():
        logger.warning("secret write for %s: security reported a failure (exit %d)", name, result.returncode)
        return False
    return True
