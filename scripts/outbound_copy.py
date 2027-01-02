#!/usr/bin/env python3
"""Copy a message that its sender already put on one surface to the other surfaces that are on.

    printf '%s' "$alert" | outbound_copy.py --already-on telegram --source daemon-watchdog
    outbound_copy.py --already-on telegram --source <name> --photo <path> [--caption <text>]
  Options:
    --format plain|html|markdown   how the text or caption is written (default: plain)

- Used by Landline's deploy/watchdog.sh (LANDLINE_ALERT_COPY_COMMAND in
  `engine/launchd/LABEL_PREFIX.daemon-watchdog.plist.template`) and by `mineru telegram photo`.
- LANDLINE_ALERT_DELIVERED=0 in the environment: the sender's own attempt failed, so the copy asks for
  a push. Anything else: the phone already buzzed.
- Obeys `config/outbound.json`. Never adds the message to the AI session.
- Exit 0 = copied, or no other surface is on and set up; 1 = the copy failed (reason on stderr, never
  the text). Nothing on stdout.

Python 3.9, stdlib only.
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.outbound import MediaKind, OutboundMessage, TextFormat
from lib.outbound.copies import copy_to_other_surfaces
from lib.outbound.registry import surface_names

DELIVERED_ENV = "LANDLINE_ALERT_DELIVERED"
NOT_DELIVERED = "0"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Copy an already sent message to the other surfaces.")
    parser.add_argument("--already-on", required=True, choices=surface_names(), help="the surface that has it")
    parser.add_argument("--source", required=True, help="who is sending, for per-source switches")
    parser.add_argument("--photo", help="an image file; without it the text comes from stdin")
    parser.add_argument("--caption", default="", help="the photo's caption")
    parser.add_argument("--format", default=TextFormat.PLAIN.value, choices=[text_format.value for text_format in TextFormat])
    return parser


def main() -> int:
    """Build the message and copy it."""
    arguments = build_parser().parse_args()
    text_format = TextFormat(arguments.format)
    if arguments.photo:
        message = OutboundMessage.from_media(arguments.photo, MediaKind.PHOTO, arguments.source, arguments.caption, text_format)
    else:
        text = sys.stdin.read()
        if not text.strip():
            print("outbound_copy: empty text, nothing to copy", file=sys.stderr)
            return 1
        message = OutboundMessage.from_text(text, arguments.source, text_format)
    already_pinged = os.environ.get(DELIVERED_ENV) != NOT_DELIVERED
    return 0 if copy_to_other_surfaces(message, arguments.already_on, already_pinged) else 1


if __name__ == "__main__":
    sys.exit(main())
