#!/usr/bin/env python3
"""Send one photo with an HTML caption to the owner, on every surface that is on.

    telegram_send_photo.py <image> [--caption <html>]

For a plain-text caption use `deliver-output.py --photo`; Python code calls `lib.outbound.deliver`.
The name is older than the web chat: Telegram is one of the surfaces. Python 3.9, stdlib only.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.outbound import MediaKind, OutboundMessage, TextFormat, deliver

SOURCE = "telegram-send-photo"


def send_photo(image_path: Path, caption: str) -> bool:
    """Send the image; `caption` is Telegram's HTML. True when at least one surface delivered."""
    if not Path(image_path).is_file():
        raise FileNotFoundError(f"image not found: {image_path}")
    return deliver(OutboundMessage.from_media(image_path, MediaKind.PHOTO, SOURCE, caption, TextFormat.HTML)).succeeded


def main() -> None:
    parser = argparse.ArgumentParser(description="Send a photo + caption to the owner on every surface that is on.")
    parser.add_argument("image", type=Path)
    parser.add_argument("--caption", default="", help="Caption in Telegram's HTML (escape &, < and >).")
    arguments = parser.parse_args()
    sys.exit(0 if send_photo(arguments.image, arguments.caption) else 1)


if __name__ == "__main__":
    main()
