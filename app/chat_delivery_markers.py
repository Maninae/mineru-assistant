"""Undelivered / delivered markers for owner messages (phase-2 contract section 15).

`send` appends the `user_msg` before it spools the text. When that spool write
fails, the transcript holds a message the agent never received, so the web app
appends a marker the client can see after a reload:
    {"type": "notice", "body": null, "meta": {"undelivered": "<client_msg_id>"}}
and, once a retry of that id spools:
    {"type": "notice", "body": null, "meta": {"delivered": "<client_msg_id>"}}
The client renders a `user_msg` whose latest marker is `undelivered` as
"Not sent / Retry" and retries with the original id.

- Markers carry no body, so they draw nothing and never reach a push preview.
- A marker append can fail like any append (lock timeout, disk): callers log the
  class name and carry on; `ledger_marker_state` in chat_idempotency remembers an
  open `undelivered` so the next duplicate resend of that id retries the
  `delivered` marker.

Python 3.9, stdlib only.
"""

from pathlib import Path
from typing import Dict, Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib import chat_event_log

MARKER_ORIGIN = "webchat"
UNDELIVERED_KEY = "undelivered"
DELIVERED_KEY = "delivered"


def append_marker(chat_dir: Path, key: str, client_msg_id: str) -> Dict:
    """Append one body-less marker notice; raises like `append_event`."""
    return chat_event_log.append_event(chat_dir, "notice", MARKER_ORIGIN, meta={key: client_msg_id})


def marker_of_event(event: Dict) -> Optional[tuple]:
    """(key, client_msg_id) when `event` is a well-formed marker notice, else None."""
    if event.get("type") != "notice":
        return None
    meta = event.get("meta")
    if not isinstance(meta, dict):
        return None
    for key in (UNDELIVERED_KEY, DELIVERED_KEY):
        if chat_spool.is_valid_client_id(meta.get(key)):
            return key, meta[key]
    return None
