"""Send idempotency for the web chat: `client_msg_id` -> `{"seq", "spooled"}`.

`POST /api/chat/send` appends the `user_msg` event and then writes the spool
file. `spooled=False` marks an id whose append landed but whose spool write
failed: a retry reuses that seq and spools again without a second `user_msg`.

Startup seeding (one pass over the log) rebuilds the ledger from recent
`user_msg` events. An id counts as spooled when ANY of these hold:
  - an `ack` event names it (the daemon acks every item it drains),
  - its spool file still sits in `inbound/` (daemon down or busy),
  - it is older than the oldest ephemeral event left in the log (compaction may
    have dropped its ack; ephemeral history after that point is complete).
Otherwise the spool write was lost (failure or crash between the two writes) and
a client retry re-spools it. An id whose latest delivery marker is `undelivered`
(chat_delivery_markers.py) counts as spooled only on positive evidence (an ack
or a pending file), never by the compaction inference, and its entry keeps
`marker_open` so a later successful (or duplicate) send appends `delivered`.

Events mirrored from Telegram (origin `telegram`) never count: only a `user_msg` with
origin `webchat` is a web message, and an ack or delivery marker with a mirrored origin
is ignored (the daemon never writes web-only meta on mirrored events; this is defense in
depth against one that did).

The same scan seeds the pause/unlock ledgers (`spool_only_ids`): ids an ack
names or a pending file carries that no `user_msg` uses, so a client retrying
an unlock across a restart does not hand the daemon the passphrase twice.

Python 3.9, stdlib only.
"""

import collections
from pathlib import Path
from typing import Dict, List, Optional, Set

import chat_delivery_markers
import chat_spool
from lib import chat_event_log

IDEMPOTENCY_SEED_EVENTS = 500
IDEMPOTENCY_LEDGER_MAX = 2000
SPOOL_NAME_ID_SEPARATOR = "-"
SPOOL_NAME_SUFFIX = ".json"
WEB_USER_MSG_ORIGIN = "webchat"
# Events the daemon copies into the web log from another transport: never web messages.
MIRRORED_ORIGINS = frozenset({"telegram"})


def pending_spool_ids_in_order(chat_dir: Path) -> List[str]:
    """client_msg_ids that still have a file in `inbound/` (not yet consumed), in arrival (name) order."""
    inbound_dir = Path(chat_dir) / chat_spool.INBOUND_DIRNAME
    try:
        names = sorted(entry.name for entry in inbound_dir.iterdir())
    except FileNotFoundError:
        return []
    pending: List[str] = []
    for name in names:
        if name.startswith(".") or not name.endswith(SPOOL_NAME_SUFFIX):
            continue
        _, _, client_msg_id = name[: -len(SPOOL_NAME_SUFFIX)].partition(SPOOL_NAME_ID_SEPARATOR)
        if chat_spool.is_valid_client_id(client_msg_id):
            pending.append(client_msg_id)
    return pending


def ids_with_pending_spool_files(chat_dir: Path) -> Set[str]:
    """The same ids as a set."""
    return set(pending_spool_ids_in_order(chat_dir))


def attachment_ids_of(meta: Dict) -> Optional[List[str]]:
    """The media ids a logged `user_msg` carried (`meta.attachments`), or None for a text message."""
    attachments = meta.get("attachments")
    if not isinstance(attachments, list) or not attachments:
        return None
    ids = [item.get("media_id") for item in attachments if isinstance(item, dict)]
    return [media_id for media_id in ids if isinstance(media_id, str)] or None


class LogSeedScan:
    """What one pass over the log tells the ledgers (see the module docstring)."""

    def __init__(self) -> None:
        self.recent_user_msgs: "collections.deque" = collections.deque(maxlen=IDEMPOTENCY_SEED_EVENTS)
        self.user_msg_ids: Set[str] = set()
        self.acked_ids: Dict[str, None] = {}   # ordered: oldest ack first
        self.latest_marker: Dict[str, str] = {}
        self.oldest_ephemeral_seq: Optional[int] = None
        self.pending_ids: List[str] = []       # ordered by spool name (arrival)

    @property
    def spool_only_ids(self) -> List[str]:
        """Ids the daemon received or still has pending that belong to pause/unlock, not to a send; oldest first."""
        ordered: Dict[str, None] = {}
        for client_msg_id in list(self.acked_ids) + self.pending_ids:
            if client_msg_id not in self.user_msg_ids:
                ordered.pop(client_msg_id, None)
                ordered[client_msg_id] = None
        return list(ordered)


def scan_log_for_seed(chat_dir: Path) -> LogSeedScan:
    """One pass over the log plus one listing of `inbound/`."""
    scan = LogSeedScan()
    for event in chat_event_log.iter_log_events(Path(chat_dir) / chat_event_log.LOG_FILENAME):
        meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
        event_type = event.get("type")
        mirrored = event.get("origin") in MIRRORED_ORIGINS
        if event_type == "user_msg":
            if event.get("origin") != WEB_USER_MSG_ORIGIN or not chat_spool.is_valid_client_id(meta.get("client_msg_id")):
                continue
            body = event.get("body") if isinstance(event.get("body"), str) else ""
            scan.recent_user_msgs.append((meta["client_msg_id"], event["seq"], body, attachment_ids_of(meta)))
            scan.user_msg_ids.add(meta["client_msg_id"])
        elif event_type in chat_event_log.EPHEMERAL_EVENT_TYPES:
            if scan.oldest_ephemeral_seq is None:
                scan.oldest_ephemeral_seq = event["seq"]
            # A mirrored ephemeral still dates the compaction point; only its ack payload is ignored.
            if event_type == "ack" and not mirrored and isinstance(meta.get("client_msg_ids"), list):
                for acked in meta["client_msg_ids"]:
                    scan.acked_ids.pop(str(acked), None)
                    scan.acked_ids[str(acked)] = None
        elif not mirrored:
            marker = chat_delivery_markers.marker_of_event(event)
            if marker is not None:
                scan.latest_marker[marker[1]] = marker[0]
    scan.pending_ids = pending_spool_ids_in_order(chat_dir)
    return scan


class ChatIdempotencyLedger:
    """Bounded `client_msg_id` ledger, oldest evicted first."""

    def __init__(self) -> None:
        self.entries: "collections.OrderedDict[str, Dict]" = collections.OrderedDict()
        self.seeded = False

    def get(self, client_msg_id: str) -> Optional[Dict]:
        return self.entries.get(client_msg_id)

    def put(self, client_msg_id: str, seq: Optional[int], spooled: bool, marker_open: bool = False,
            text: Optional[str] = None, attachment_ids: Optional[List[str]] = None) -> None:
        """`marker_open`: an `undelivered` marker is in the log with no `delivered` after it.

        `text` / `attachment_ids`: the body and media ids logged for this id, kept only while it
        is not spooled (a retry spools exactly those, never the retry request's).
        """
        self.entries[client_msg_id] = {"seq": seq, "spooled": spooled, "marker_open": marker_open,
                                       "text": None if spooled else text,
                                       "attachment_ids": None if spooled else attachment_ids}
        self.entries.move_to_end(client_msg_id)
        while len(self.entries) > IDEMPOTENCY_LEDGER_MAX:
            self.entries.popitem(last=False)

    def clear(self) -> None:
        self.entries.clear()
        self.seeded = False

    def seed_from_log(self, chat_dir: Path) -> int:
        """Rebuild from the log (rules in the module docstring). Returns how many ids were seeded."""
        return self.seed_from_scan(scan_log_for_seed(chat_dir))

    def seed_from_scan(self, scan: LogSeedScan) -> int:
        """Send ledger: one entry per recent `user_msg`. Returns how many ids were seeded."""
        seeded_count = 0
        pending_ids = set(scan.pending_ids)
        for client_msg_id, seq, body, attachment_ids in scan.recent_user_msgs:
            if client_msg_id in self.entries:
                continue
            received = client_msg_id in scan.acked_ids or client_msg_id in pending_ids
            marker_open = scan.latest_marker.get(client_msg_id) == chat_delivery_markers.UNDELIVERED_KEY
            # No ephemeral event at all means the daemon never consumed anything (every drain acks).
            history_may_be_compacted = scan.oldest_ephemeral_seq is not None and seq < scan.oldest_ephemeral_seq
            spooled = received or (history_may_be_compacted and not marker_open)
            self.put(client_msg_id, seq, spooled=spooled, marker_open=marker_open, text=body,
                     attachment_ids=attachment_ids)
            seeded_count += 1
        self.seeded = True
        return seeded_count

    def seed_spool_only(self, client_msg_ids: List[str]) -> int:
        """Pause/unlock ledger: mark ids the daemon already has as spooled (oldest first in, NEWEST kept)."""
        added = 0
        for client_msg_id in client_msg_ids[-IDEMPOTENCY_LEDGER_MAX:]:
            if client_msg_id not in self.entries:
                self.put(client_msg_id, None, spooled=True)
                added += 1
        self.seeded = True
        return added
