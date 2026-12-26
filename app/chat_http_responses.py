"""Response and request-parsing helpers shared by the web chat routes (chat_endpoints.py).

Every chat response is JSON and `Cache-Control: no-store`; a chat-not-allowed route is
byte-identical to the dispatcher's own unknown-route 404.

Python 3.9, stdlib only.
"""

import json
from typing import Dict, Optional, Tuple

from http_helpers import DEFAULT_TEXT_ENCODING, apply_security_headers, error_response

Response = Tuple[int, Dict[str, str], bytes]

ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})


def chat_json_response(payload: Dict, status: int = 200) -> Response:
    """JSON response that is never cached."""
    body = json.dumps(payload, ensure_ascii=False).encode(DEFAULT_TEXT_ENCODING)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body)),
        "Cache-Control": "no-store",
    }
    return status, apply_security_headers(headers), body


def chat_error(status: int, message: str) -> Response:
    return chat_json_response({"error": message}, status=status)


def rate_limited(retry_after: int) -> Response:
    status, headers, body = chat_error(429, "too many requests")
    headers["Retry-After"] = str(retry_after)
    return status, headers, body


def chat_busy() -> Response:
    """503 for a log lock held past its wait deadline; the client retries with the same id."""
    status, headers, body = chat_error(503, "chat busy")
    headers["Retry-After"] = "1"
    return status, headers, body


def unknown_route() -> Response:
    """Byte-identical to the dispatcher's own 404 (chat not allowed must look like no route)."""
    return error_response(404, "not found")


def is_cross_site_fetch(headers) -> bool:
    """A present Sec-Fetch-Site other than same-origin/none means another site asked."""
    fetch_site = headers.get("Sec-Fetch-Site") if headers is not None else None
    return fetch_site is not None and fetch_site.strip().lower() not in ALLOWED_FETCH_SITES


def parse_json_object(raw_body: bytes) -> Optional[Dict]:
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):   # RecursionError: deeply nested arrays
        return None
    return payload if isinstance(payload, dict) else None
