"""Attachments on `POST /api/chat/send` (Phase 3 contract section 3).

- `parse_attachment_ids(payload)`: None when the body carries no (or an empty)
  `attachments`; else 1-10 distinct, regex-checked media ids; raises BadAttachments.
- `resolve_attachments(chat_dir, ids, client_msg_id)`: each id needs a valid sidecar
  with origin `upload` that is `pending`, or `sent` for this same `client_msg_id`
  (an idempotent retry); all one kind; only photos may number more than one.
- `user_msg_attachment` / `spool_attachment`: the two shapes copied from a sidecar.

Every violation is the same `400 {"error":"bad_attachments"}`; nothing here logs ids.

Python 3.9, stdlib only.
"""

from pathlib import Path
from typing import Dict, List, Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib.chat_media_store import is_valid_media_id, read_sidecar

MAX_ATTACHMENTS = 10
BAD_ATTACHMENTS = "bad_attachments"


class BadAttachments(Exception):
    """The attachments list breaks a contract rule (one shared 400)."""


def parse_attachment_ids(payload: Dict) -> Optional[List[str]]:
    raw = payload.get("attachments")
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list) or len(raw) > MAX_ATTACHMENTS:
        raise BadAttachments(BAD_ATTACHMENTS)
    if not all(is_valid_media_id(media_id) for media_id in raw) or len(set(raw)) != len(raw):
        raise BadAttachments(BAD_ATTACHMENTS)
    return list(raw)


def resolve_attachments(chat_dir: Path, media_ids: List[str], client_msg_id: str) -> List[Dict]:
    sidecars = []
    for media_id in media_ids:
        sidecar = read_sidecar(chat_dir, media_id)
        if sidecar is None or sidecar["origin"] != "upload":
            raise BadAttachments(BAD_ATTACHMENTS)
        if sidecar["state"] == "sent" and sidecar["client_msg_id"] != client_msg_id:
            raise BadAttachments(BAD_ATTACHMENTS)
        sidecars.append(sidecar)
    kinds = {sidecar["kind"] for sidecar in sidecars}
    if len(kinds) != 1 or (len(sidecars) > 1 and kinds != {"photo"}):
        raise BadAttachments(BAD_ATTACHMENTS)
    return sidecars


def user_msg_attachment(sidecar: Dict) -> Dict:
    return {key: sidecar[key] for key in ("media_id", "kind", "mime", "size", "duration_s", "width", "height", "name")}


def spool_attachment(sidecar: Dict) -> Dict:
    return {key: sidecar[key] for key in ("media_id", "kind", "mime", "ext", "size", "duration_s")}
