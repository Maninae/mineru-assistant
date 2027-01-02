#!/usr/bin/env python3
"""Deliver content to the owner on every surface that is on (Telegram, web chat, ...).

    deliver-output.py <file.md>          a brief: Markdown, plus a session pointer and its own push
    deliver-output.py --raw <text>       one line of Markdown, mirrored into the session
    deliver-output.py --plain-file <p>   a file's text exactly as written, no formatting
    deliver-output.py --photo <p> [--caption <text>]
  Options:
    --source <name>                      who is sending, for per-source switches (before --raw)
    --again-on <surface>                 a repeat of a --raw text that already arrived elsewhere: this
                                         surface only, no second copy in the session (before --raw)
    --imessage <number> | --imessage-keychain <service>   also copy it to another person
    --imessage-format <name>             how that copy is formatted

Exit 0 means at least one surface delivered; 1 means none did, or the input was unusable. After exit 0
a stdout line "Phone not pinged: telegram" means the message arrived, but the surface that rings the
phone failed: an urgent sender repeats it with `--again-on telegram` or alerts another way. The work
is in `lib/outbound/` (see its CLAUDE.md); surfaces are switched with `bin/outbound`.
Python 3.9, stdlib only.
"""

import sys
from pathlib import Path
from typing import List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.imessage_format import format_for_imessage_by_name
from lib.outbound import DeliveryResult, MediaKind, OutboundMessage, TextFormat, deliver
from lib.outbound.brief_push import fire_web_push_for_brief
from lib.outbound.imessage_copy import (
    extract_imessage_format, extract_imessage_recipient, send_imessage, send_imessage_photo,
)
from lib.outbound.registry import surface_label, surface_names
from lib.outbound.session_inject import build_inject_pointer, enqueue_after_delivery, warn_if_triage_manifest_missing
# Imported from here by path in older scripts; new code uses `lib.outbound.deliver`.
from lib.outbound.session_inject import enqueue_for_session  # noqa: F401
from lib.outbound.telegram_credentials import keychain_get  # noqa: F401
from lib.outbound.telegram_legacy import load_telegram_config, send_telegram, send_telegram_photo  # noqa: F401

RAW_SOURCE = "raw"
PHOTO_SOURCE = "photo"
# Callers match on this (health_watchdog/alerting.py, recovery_doctor/delivery.py): keep the wording.
PHONE_NOT_PINGED_PREFIX = "Phone not pinged: "
USAGE = """Usage: deliver-output.py <file_path> [--imessage <number> | --imessage-keychain <service>] [--imessage-format <name>]
       deliver-output.py --raw <text>
       deliver-output.py --plain-file <path>
       deliver-output.py --photo <path> [--caption <text>] [--imessage <number> | --imessage-keychain <service>]
       deliver-output.py --again-on <surface> --raw <text>
       (any of them: --source <name> first, to name the sender)"""


def fail(reason: str) -> None:
    print(reason, file=sys.stderr)
    sys.exit(1)


def extract_photo_args(argv: List[str]) -> Tuple[List[str], Optional[str], Optional[str]]:
    """Pop --photo <path> and --caption <text> from argv.

    --photo alone is enough — --caption is optional. Both flags may appear
    anywhere in argv (parser is positional-agnostic). Returns
    (argv_without_the_flags, photo_path_or_None, caption_or_None).

    Scope guard: --caption is ONLY consumed when --photo is also present in
    argv. Otherwise it round-trips through untouched so a future text-mode
    or --raw command that legitimately wants a `--caption` flag can define
    its own semantics without this extractor stealing the value. This is
    the fix for the audit L2 finding.
    """
    photo_present = "--photo" in argv
    out: List[str] = []
    photo: Optional[str] = None
    caption: Optional[str] = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--photo" and i + 1 < len(argv):
            photo = argv[i + 1]
            i += 2
            continue
        if tok == "--caption" and i + 1 < len(argv) and photo_present:
            caption = argv[i + 1]
            i += 2
            continue
        out.append(tok)
        i += 1
    return out, photo, caption


def extract_leading_option(argv: List[str], flag: str) -> Tuple[List[str], Optional[str]]:
    """Pop `flag <name>`. Looks only before `--raw`, so a raw text may contain the word."""
    options_end = argv.index("--raw") if "--raw" in argv else len(argv)
    if flag not in argv[:options_end]:
        return argv, None
    position = argv.index(flag)
    if position + 1 >= options_end:
        fail(f"{flag} needs a name")
    return argv[:position] + argv[position + 2:], argv[position + 1]


def delivered_via(result: DeliveryResult) -> str:
    """\"Telegram and the web chat\"."""
    return " and ".join(surface_label(name) for name in result.delivered_surfaces)


def deliver_or_exit(message: OutboundMessage, what: str, suffix: str = "",
                    only_on: Optional[str] = None) -> DeliveryResult:
    """Send it and print one line per surface that got it; exit 1 when none did."""
    result = deliver(message, surfaces=None if only_on is None else [only_on])
    if not result.succeeded:
        sys.exit(1)
    for index, name in enumerate(result.delivered_surfaces):
        print(f"{'Also delivered' if index else 'Delivered'} {what} via {surface_label(name)}{suffix}")
    if result.surfaces_to_retry_for_a_ping:
        print(PHONE_NOT_PINGED_PREFIX + " ".join(result.surfaces_to_retry_for_a_ping))
    return result


def read_content(path: Path) -> str:
    """The file's text; exits 1 when it is missing or blank."""
    if not path.exists():   # not is_file(): a shell may pass `<(...)`
        fail(f"File not found: {path}")
    content = path.read_text(encoding="utf-8")
    exit_if_blank(content)
    return content


def exit_if_blank(content: str) -> None:
    if not content.strip():
        fail("Empty content, skipping delivery")


def deliver_photo(photo_path: str, caption: Optional[str], source: Optional[str], imessage_number: Optional[str]) -> None:
    """A photo with a plain-text caption. Not mirrored into the session."""
    deliver_or_exit(OutboundMessage.from_media(photo_path, MediaKind.PHOTO, source or PHOTO_SOURCE, caption),
                    f"photo {photo_path}")
    if imessage_number:
        send_imessage_photo(photo_path, caption, imessage_number)


def deliver_plain_file(path: Path, source: Optional[str]) -> None:
    """A file's text with no formatting, for text another program wrote: nothing in it becomes markup.

    Surfaces may still turn a bare URL into a link, so the caller defangs those.
    """
    content = read_content(path)
    deliver_or_exit(OutboundMessage.from_text(content, source or path.stem, TextFormat.PLAIN),
                    f"{len(content)} chars", " as plain text")
    enqueue_after_delivery(path.stem, content)


def deliver_raw(text: str, source: Optional[str], imessage_number: Optional[str], imessage_format: str) -> None:
    """One message given on the command line."""
    exit_if_blank(text)
    deliver_or_exit(OutboundMessage.from_text(text, source or RAW_SOURCE), f"{len(text)} chars")
    if imessage_number:
        send_imessage(format_for_imessage_by_name(text, imessage_format), imessage_number)
    enqueue_after_delivery(RAW_SOURCE, text)


def repeat_raw(text: str, source: Optional[str], surface: str) -> None:
    """A message that already arrived elsewhere, on one more surface; it is in the session already."""
    exit_if_blank(text)
    deliver_or_exit(OutboundMessage.from_text(text, source or RAW_SOURCE), f"{len(text)} chars", only_on=surface)


def deliver_brief(path: Path, source: Optional[str], imessage_number: Optional[str], imessage_format: str) -> None:
    """A Markdown file: the session gets a pointer to it, and it fires its own deep-linked push."""
    content = read_content(path)
    result = deliver_or_exit(OutboundMessage.from_text(content, source or path.stem, has_own_push=True),
                             f"{len(content)} chars")
    if imessage_number:
        send_imessage(format_for_imessage_by_name(content, imessage_format), imessage_number)
    warn_if_triage_manifest_missing(path)
    enqueue_after_delivery(path.stem, build_inject_pointer(path.stem, path, content, delivered_via(result)))
    fire_web_push_for_brief(path, content)


def main() -> None:
    argv, source = extract_leading_option(sys.argv[1:], "--source")
    argv, again_on = extract_leading_option(argv, "--again-on")
    if again_on is not None:
        if again_on not in surface_names() or argv[:1] != ["--raw"]:
            fail(f"--again-on needs one of {', '.join(surface_names())}, then --raw <text>")
        repeat_raw(" ".join(argv[1:]), source, again_on)
        return
    argv, imessage_number = extract_imessage_recipient(argv)
    argv, imessage_format = extract_imessage_format(argv)
    argv, photo_path, caption = extract_photo_args(argv)
    if photo_path:
        if argv:
            print(f"Ignoring {len(argv)} extra args in --photo mode", file=sys.stderr)
        deliver_photo(photo_path, caption, source, imessage_number)
    elif not argv:
        fail(USAGE)
    elif argv[0] == "--plain-file":
        if len(argv) != 2:
            fail("Usage: deliver-output.py --plain-file <path>")
        deliver_plain_file(Path(argv[1]), source)
    elif argv[0] == "--raw":
        deliver_raw(" ".join(argv[1:]), source, imessage_number, imessage_format)
    else:
        deliver_brief(Path(argv[0]), source, imessage_number, imessage_format)


if __name__ == "__main__":
    main()
