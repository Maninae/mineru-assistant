#!/usr/bin/env python3
"""Send one video with a plain-text caption to the owner, on every surface that is on.

    telegram_send_video.py <video.mp4> [--caption <text>]

Telegram takes up to 50 MB; a larger file can still reach the web chat. The name is older than the
web chat: Telegram is one of the surfaces. Python 3.9, stdlib only.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.outbound import MediaKind, OutboundMessage, deliver

SOURCE = "telegram-send-video"


def send_video(video_path: Path, caption: str) -> bool:
    """Send the video. True when at least one surface delivered."""
    if not Path(video_path).is_file():
        raise FileNotFoundError(f"video not found: {video_path}")
    return deliver(OutboundMessage.from_media(video_path, MediaKind.VIDEO, SOURCE, caption)).succeeded


def main() -> None:
    parser = argparse.ArgumentParser(description="Send a video + caption to the owner on every surface that is on.")
    parser.add_argument("video", type=Path)
    parser.add_argument("--caption", default="", help="Plain-text caption.")
    arguments = parser.parse_args()
    sys.exit(0 if send_video(arguments.video, arguments.caption) else 1)


if __name__ == "__main__":
    main()
