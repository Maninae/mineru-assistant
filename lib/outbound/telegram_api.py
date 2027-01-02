"""Telegram Bot API requests: text, photo, video. Knows HTTP; knows nothing about routing or formats.

- Every failure is a `SurfaceFailed` whose text is safe to print: the API's own error description can
  quote the message and the URL holds the token, so neither is ever passed on.
- HTTP 429 is retried once after the reply's `retry_after` (capped). `dispatcher.deliver` may return
  before a long wait is over when another surface has the message; the Telegram copy is then lost.
- Only a file that starts like an image or a video is uploaded, so a path that leads to some other
  file (a link, a mix-up) never leaves the machine.
- Request bytes are pinned by `tests/test_outbound_telegram_bytes.py`.

Python 3.9, stdlib only.
"""

import http.client
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from lib.chat_media_sniff import detect_image_format
from lib.outbound.surface import SurfaceFailed
from lib.outbound.telegram_credentials import TelegramCredentials

API_BASE_URL = "https://api.telegram.org"
TELEGRAM_MSG_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_VIDEO_MAX_BYTES = 50 * 1024 * 1024
TEXT_TIMEOUT_SECONDS = 30
PHOTO_TIMEOUT_SECONDS = 60
VIDEO_TIMEOUT_SECONDS = 180
MEDIA_HEAD_BYTES = 16

RATE_LIMIT_STATUS = 429
RETRY_AFTER_DEFAULT_SECONDS = 5
RETRY_AFTER_CAP_SECONDS = 60

# Error descriptions worth naming in a log; anything else stays a bare status code.
KNOWN_ERROR_REASONS = (
    "can't parse entities",
    "message is too long",
    "message text is empty",
    "chat not found",
    "bot was blocked by the user",
    "PHOTO_INVALID_DIMENSIONS",
    "IMAGE_PROCESS_FAILED",
    "file is too big",
)


def chunk_message(text: str, limit: int = TELEGRAM_MSG_LIMIT) -> List[str]:
    """Split text into Telegram-sized chunks at paragraph, line or word boundaries."""
    chunks: List[str] = []
    remaining = text
    while len(remaining) > limit:
        for separator in ("\n\n", "\n", " "):
            cut = remaining[:limit].rfind(separator)
            if cut > limit // 4:   # a cut near the start would make a stub chunk
                chunks.append(remaining[:cut])
                remaining = remaining[cut + len(separator):]
                break
        else:
            chunks.append(remaining[:limit])
            remaining = remaining[limit:]
    if remaining or not chunks:
        chunks.append(remaining)
    return chunks


def parse_telegram_retry_after_seconds(error_body: str) -> float:
    """The capped wait from a 429 body, or the default when absent or unparseable."""
    try:
        retry_after = json.loads(error_body).get("parameters", {}).get("retry_after")
    except (ValueError, AttributeError):
        retry_after = None
    if not isinstance(retry_after, (int, float)) or retry_after < 0:
        return RETRY_AFTER_DEFAULT_SECONDS
    return min(retry_after, RETRY_AFTER_CAP_SECONDS)


def safe_reason(status_code: object, error_body: str) -> str:
    """`HTTP 400 (chat not found)`: the status, plus the description only when it is a known phrase."""
    known = next((reason for reason in KNOWN_ERROR_REASONS if reason in error_body), None)
    return f"HTTP {status_code}" + (f" ({known})" if known else "")


def urlopen_with_one_rate_limit_retry(request: urllib.request.Request, timeout: int) -> Dict:
    """POST and return the decoded reply; one retry on HTTP 429, every other error propagates."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as rate_limit_error:
        if rate_limit_error.code != RATE_LIMIT_STATUS:
            raise
        error_body = rate_limit_error.read().decode("utf-8", errors="replace")
        wait_seconds = parse_telegram_retry_after_seconds(error_body)
        print(f"Telegram HTTP 429: one retry after {wait_seconds}s, if the send has that long", file=sys.stderr)
        time.sleep(wait_seconds)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def call_bot_api(credentials: TelegramCredentials, method: str, body: bytes, content_type: str, timeout: int) -> None:
    """POST one Bot API call; raises SurfaceFailed unless Telegram answered ok."""
    request = urllib.request.Request(f"{API_BASE_URL}/bot{credentials.token}/{method}", data=body,
                                     headers={"Content-Type": content_type})
    try:
        reply = urlopen_with_one_rate_limit_retry(request, timeout)
    except urllib.error.HTTPError as http_error:
        try:
            error_body = http_error.read().decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException):
            error_body = ""
        raise SurfaceFailed(f"{method} {safe_reason(http_error.code, error_body)}") from None
    except urllib.error.URLError as url_error:
        raise SurfaceFailed(f"{method} network error ({type(url_error.reason).__name__})") from None
    except (OSError, http.client.HTTPException, ValueError) as transport_error:
        raise SurfaceFailed(f"{method} {type(transport_error).__name__}") from None
    if not isinstance(reply, dict) or not reply.get("ok"):
        raise SurfaceFailed(f"{method} {safe_reason('200 without ok', json.dumps(reply))}")


def post_text(credentials: TelegramCredentials, text: str, parse_mode: Optional[str],
              after_each_chunk: Optional[Callable[[], None]] = None) -> None:
    """sendMessage, in as many chunks as the text needs. Stops at the first failed chunk."""
    for chunk in chunk_message(text):
        payload = {"chat_id": credentials.chat_id, "text": chunk, "disable_web_page_preview": True}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        call_bot_api(credentials, "sendMessage", json.dumps(payload).encode("utf-8"), "application/json",
                     TEXT_TIMEOUT_SECONDS)
        if after_each_chunk is not None:
            after_each_chunk()


def sanitize_multipart_filename(name: str) -> str:
    """A filename safe inside a Content-Disposition header.

    CR, LF and `"` could inject headers, so control characters and quotes go; an empty result
    becomes a placeholder because some servers reject `filename=""`.
    """
    cleaned = "".join(ch for ch in os.path.basename(name or "") if ch >= " " and ch not in '"\\')
    return re.sub(r"\s+", " ", cleaned).strip() or "upload.bin"


def build_multipart_body(fields: List[Tuple[str, str]], file_field: str, file_name: str, file_type: str,
                         file_bytes: bytes) -> Tuple[bytes, str]:
    """A multipart/form-data body (fields in order, then the file) and its Content-Type."""
    boundary = "----mineru" + uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
             for name, value in fields]
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{file_name}"\r\n'
                  f"Content-Type: {file_type}\r\n\r\n").encode("utf-8"))
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def starts_like_media(head: bytes) -> bool:
    """JPEG, PNG, GIF or WebP; or a container (MP4, MOV, HEIC: `ftyp`; WebM: EBML)."""
    return (detect_image_format(head) is not None or head[4:8] == b"ftyp"
            or head.startswith(b"\x1a\x45\xdf\xa3"))


def read_upload(path: Path) -> bytes:
    """The file to upload; SurfaceFailed (without its path) when it is missing or not an image or video."""
    if not path.is_file():
        raise SurfaceFailed("the media file is missing or not a regular file")
    file_bytes = path.read_bytes()
    if not starts_like_media(file_bytes[:MEDIA_HEAD_BYTES]):
        raise SurfaceFailed("the media file is not an image or a video")
    return file_bytes


def caption_fields(caption: str, parse_mode: Optional[str]) -> List[Tuple[str, str]]:
    """The caption and its parse mode, or nothing when there is no caption."""
    if not caption:
        return []
    return [("caption", caption)] + ([("parse_mode", parse_mode)] if parse_mode else [])


def post_photo(credentials: TelegramCredentials, path: Path, caption: str, parse_mode: Optional[str],
               upload_name: Optional[str] = None) -> None:
    """sendPhoto. `caption` must already fit TELEGRAM_CAPTION_LIMIT; `upload_name` replaces the file's own name."""
    photo_bytes = read_upload(path)
    fields = [("chat_id", credentials.chat_id)] + caption_fields(caption, parse_mode)
    body, content_type = build_multipart_body(
        fields, "photo", sanitize_multipart_filename(upload_name or path.name),
        mimetypes.guess_type(path.name)[0] or "application/octet-stream", photo_bytes)
    call_bot_api(credentials, "sendPhoto", body, content_type, PHOTO_TIMEOUT_SECONDS)


def post_video(credentials: TelegramCredentials, path: Path, caption: str, parse_mode: Optional[str]) -> None:
    """sendVideo. `caption` must already fit TELEGRAM_CAPTION_LIMIT; files over 50 MB are refused unread."""
    if path.is_file() and path.stat().st_size > TELEGRAM_VIDEO_MAX_BYTES:
        raise SurfaceFailed("the video is over the Bot API's 50 MB limit")
    video_bytes = read_upload(path)
    fields = [("chat_id", credentials.chat_id), ("supports_streaming", "true")] + caption_fields(caption, parse_mode)
    # Telegram ignores the sender-side filename and type; constants keep path text out of the header.
    body, content_type = build_multipart_body(fields, "video", "video.mp4", "video/mp4", video_bytes)
    call_bot_api(credentials, "sendVideo", body, content_type, VIDEO_TIMEOUT_SECONDS)
