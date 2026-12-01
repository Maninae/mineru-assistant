#!/usr/bin/env python3
"""Send one video file + caption to the operator's Telegram chat via the Bot API.

Sibling of `telegram_send_photo.py`; credentials come from the same Keychain-first
loader in `deliver-output.py`, so token handling lives in one place.

- Stdlib only (urllib + a hand-built multipart body). Python 3.9 compatible.
- The Bot API accepts videos up to 50 MB; larger files are refused before any upload.
- The token appears only in the request URL, never in argv or logs.
"""

import argparse
import importlib.util
import json
import logging
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Tuple

DELIVER_OUTPUT_SPEC = importlib.util.spec_from_file_location(
    "deliver_output_module",
    Path(__file__).resolve().parent / "deliver-output.py",
)
deliver_output = importlib.util.module_from_spec(DELIVER_OUTPUT_SPEC)
DELIVER_OUTPUT_SPEC.loader.exec_module(deliver_output)  # type: ignore[union-attr]
load_telegram_config = deliver_output.load_telegram_config

logger = logging.getLogger(__name__)

TELEGRAM_VIDEO_MAX_BYTES = 50 * 1024 * 1024
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_VIDEO_TIMEOUT_SECONDS = 180
# Telegram ignores the sender-side filename; a constant keeps path text out of the header.
UPLOAD_FILENAME = "video.mp4"


def build_multipart_body(chat_id: str, caption: str, video_path: Path) -> Tuple[bytes, str]:
    """Assemble the multipart/form-data body for sendVideo. Returns (body, boundary)."""
    boundary = "----MineruBoundary" + uuid.uuid4().hex
    parts = []

    def add_field(name: str, value: str) -> None:
        parts.append(("--" + boundary).encode("utf-8"))
        parts.append(('Content-Disposition: form-data; name="%s"' % name).encode("utf-8"))
        parts.append(b"")
        parts.append(value.encode("utf-8"))

    add_field("chat_id", chat_id)
    add_field("supports_streaming", "true")
    if caption:
        add_field("caption", caption[:TELEGRAM_CAPTION_LIMIT])

    parts.append(("--" + boundary).encode("utf-8"))
    parts.append(('Content-Disposition: form-data; name="video"; filename="%s"' % UPLOAD_FILENAME).encode("utf-8"))
    parts.append(b"Content-Type: video/mp4")
    parts.append(b"")
    parts.append(video_path.read_bytes())
    parts.append(("--" + boundary + "--").encode("utf-8"))
    parts.append(b"")
    return b"\r\n".join(parts), boundary


def send_video(video_path: Path, caption: str) -> bool:
    """POST the video to the operator's chat. Returns True when Telegram answers ok."""
    if not video_path.is_file():
        raise FileNotFoundError("video not found: %s" % video_path)
    size_bytes = video_path.stat().st_size
    if size_bytes > TELEGRAM_VIDEO_MAX_BYTES:
        raise ValueError("video is %d bytes; the Bot API limit is %d" % (size_bytes, TELEGRAM_VIDEO_MAX_BYTES))

    token, chat_id = load_telegram_config()
    body, boundary = build_multipart_body(chat_id, caption, video_path)
    request = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendVideo" % token,
        data=body,
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary, "Content-Length": str(len(body))},
    )
    try:
        with urllib.request.urlopen(request, timeout=TELEGRAM_VIDEO_TIMEOUT_SECONDS) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as http_error:
        logger.error("Telegram HTTP %s: %s", http_error.code, http_error.read().decode("utf-8", errors="replace"))
        return False
    except urllib.error.URLError as url_error:
        logger.error("Telegram network error: %s", url_error.reason)
        return False
    if not result.get("ok"):
        logger.error("Telegram sendVideo API error: %s", result)
        return False
    logger.info("Delivered video (%d bytes, %d-char caption)", size_bytes, len(caption))
    return True


def main() -> None:
    """CLI: telegram_send_video.py <video.mp4> [--caption TEXT]."""
    parser = argparse.ArgumentParser(description="Send a video + caption to the operator's Telegram chat.")
    parser.add_argument("video", type=Path)
    parser.add_argument("--caption", default="", help="Plain-text caption (max 1024 characters).")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    sys.exit(0 if send_video(arguments.video, arguments.caption) else 1)


if __name__ == "__main__":
    main()
