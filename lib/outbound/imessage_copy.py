"""An iMessage copy of a delivery for ANOTHER person (one without Telegram or the web app).

This is not a surface: surfaces reach the owner. Every failure here is printed and swallowed, and a
recipient's number is never printed in full. Outbound only, so no firewall is involved.
Python 3.9, stdlib only.
"""

import os
import subprocess
import sys
from typing import List, Optional, Tuple

from lib.imessage_format import DEFAULT_IMESSAGE_FORMAT
from lib.outbound.telegram_credentials import keychain_get

IMSG_BIN = os.environ.get("MINERU_IMSG_BIN", "/opt/homebrew/bin/imsg")


def mask_recipient(number: str) -> str:
    """Log-safe form of an iMessage recipient: only the last 2 digits (`…89`).

    Delivery stdout lands in job logs, so a full phone number never gets printed.
    """
    digits = "".join(ch for ch in str(number) if ch.isdigit())
    return f"…{digits[-2:]}" if len(digits) >= 2 else "…"


def send_imessage_photo(
    photo_path: str,
    caption: Optional[str],
    number: str,
) -> None:
    """Send a photo via iMessage as an attachment. Non-fatal on any failure.

    Mirrors send_imessage() for the photo path: the `imsg` CLI accepts
    `--file <path>` to send an attachment, and `--text` alongside it delivers
    the caption in the same message. Any failure is logged to stderr and
    swallowed so the owner's own delivery is never broken by iMessage.
    """
    try:
        argv = [IMSG_BIN, "send", "--to", number, "--file", str(photo_path)]
        if caption:
            argv.extend(["--text", caption])
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            print(
                f"iMessage photo send failed (non-fatal): "
                f"{r.stderr.strip().replace(number, mask_recipient(number))}",
                file=sys.stderr,
            )
        else:
            print(f"Also delivered photo via iMessage to {mask_recipient(number)}")
    except (subprocess.TimeoutExpired, OSError) as imsg_error:
        print(
            f"iMessage photo send failed (non-fatal): {type(imsg_error).__name__}",
            file=sys.stderr,
        )


def send_imessage(text: str, number: str) -> None:
    """Send an iMessage copy of a delivery via the `imsg` CLI. Non-fatal.

    Powers the optional --imessage / --imessage-keychain arm so a recipient
    without Telegram (e.g. a family member) gets a clean iMessage copy. Any
    failure is logged and swallowed so it never breaks the owner's own delivery.
    """
    try:
        r = subprocess.run(
            [IMSG_BIN, "send", "--to", number, "--text", text],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0:
            masked_stderr = r.stderr.strip().replace(number, mask_recipient(number))
            print(f"iMessage send failed (non-fatal): {masked_stderr}", file=sys.stderr)
        else:
            print(f"Also delivered {len(text)} chars via iMessage to {mask_recipient(number)}")
    except (subprocess.TimeoutExpired, OSError) as imsg_error:
        print(f"iMessage send failed (non-fatal): {type(imsg_error).__name__}", file=sys.stderr)


def extract_imessage_recipient(argv: List[str]) -> Tuple[List[str], Optional[str]]:
    """Pop --imessage <number> / --imessage-keychain <service> from argv.

    Returns (argv_without_the_flag, resolved_number_or_None). --imessage-keychain
    reads the recipient number from the named Keychain service, keeping a family
    member's number out of git (the cron job references the service name, not the
    number). --imessage passes a number directly (used for self-tests).
    """
    out: List[str] = []
    number: Optional[str] = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--imessage" and i + 1 < len(argv):
            number = argv[i + 1]
            i += 2
            continue
        if tok == "--imessage-keychain" and i + 1 < len(argv):
            number = keychain_get(argv[i + 1])
            if not number:
                print(
                    f"WARNING: --imessage-keychain '{argv[i + 1]}' not found in Keychain — skipping iMessage arm",
                    file=sys.stderr,
                )
            i += 2
            continue
        out.append(tok)
        i += 1
    return out, number


def extract_imessage_format(argv: List[str]) -> Tuple[List[str], str]:
    """Pop --imessage-format <name> from argv, defaulting to DEFAULT_IMESSAGE_FORMAT.

    Selects which iMessage formatting profile (emoji map + bullet spacing) the
    reformat uses; names are the keys of lib/imessage_format.py IMESSAGE_RENDERERS
    (`pet_summary`, `household_finance`, `monthly_finance`). A report wired to the
    iMessage arm passes its own profile (e.g. `--imessage-format household_finance`).
    An unknown name degrades to the default renderer, never raises.
    """
    out: List[str] = []
    fmt = DEFAULT_IMESSAGE_FORMAT
    i = 0
    while i < len(argv):
        if argv[i] == "--imessage-format" and i + 1 < len(argv):
            fmt = argv[i + 1]
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out, fmt
