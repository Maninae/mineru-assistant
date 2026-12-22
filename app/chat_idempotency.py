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
a client retry re-spools it.

Python 3.9, stdlib only.
"""

import collections
from pathlib import Path
from typing import Dict, Optional, Set

import chat_spool
from lib import chat_event_log

IDEMPOTENCY_SEED_EVENTS = 500
IDEMPOTENCY_LEDGER_MAX = 2000
SPOOL_NAME_ID_SEPARATOR = "-"
SPOOL_NAME_SUFFIX = ".json"


def ids_with_pending_spool_files(chat_dir: Path) -> Set[str]:
    """client_msg_ids that still have a file in `inbound/` (not yet consumed)."""
    inbound_dir = Path(chat_dir) / chat_spool.INBOUND_DIRNAME
    try:
        names = [entry.name for entry in inbound_dir.iterdir()]
    except FileNotFoundError:
        return set()
    pending: Set[str] = set()
    for name in names:
        if name.startswith(".") or not name.endswith(SPOOL_NAME_SUFFIX):
            continue
        _, _, client_msg_id = name[: -len(SPOOL_NAME_SUFFIX)].partition(SPOOL_NAME_ID_SEPARATOR)
        if chat_spool.is_valid_client_id(client_msg_id):
            pending.add(client_msg_id)
    return pending


class ChatIdempotencyLedger:
    """Bounded `client_msg_id` ledger, oldest evicted first."""

    def __init__(self) -> None:
        self.entries: "collections.OrderedDict[str, Dict]" = collections.OrderedDict()
        self.seeded = False

    def get(self, client_msg_id: str) -> Optional[Dict]:
        return self.entries.get(client_msg_id)

    def put(self, client_msg_id: str, seq: Optional[int], spooled: bool) -> None:
        self.entries[client_msg_id] = {"seq": seq, "spooled": spooled}
        self.entries.move_to_end(client_msg_id)
        while len(self.entries) > IDEMPOTENCY_LEDGER_MAX:
            self.entries.popitem(last=False)

    def clear(self) -> None:
        self.entries.clear()
        self.seeded = False

    def seed_from_log(self, chat_dir: Path) -> int:
        """Rebuild from the log (rules in the module docstring). Returns how many ids were seeded."""
        recent_user_msgs = collections.deque(maxlen=IDEMPOTENCY_SEED_EVENTS)
        acked_ids: Set[str] = set()
        oldest_ephemeral_seq: Optional[int] = None
        for event in chat_event_log.iter_log_events(Path(chat_dir) / chat_event_log.LOG_FILENAME):
            meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
            event_type = event.get("type")
            if event_type == "user_msg" and chat_spool.is_valid_client_id(meta.get("client_msg_id")):
                recent_user_msgs.append((meta["client_msg_id"], event["seq"]))
            elif event_type in chat_event_log.EPHEMERAL_EVENT_TYPES:
                if oldest_ephemeral_seq is None:
                    oldest_ephemeral_seq = event["seq"]
                if event_type == "ack" and isinstance(meta.get("client_msg_ids"), list):
                    acked_ids.update(str(acked) for acked in meta["client_msg_ids"])
        pending_ids = ids_with_pending_spool_files(chat_dir)
        seeded_count = 0
        for client_msg_id, seq in recent_user_msgs:
            if client_msg_id in self.entries:
                continue
            # No ephemeral event at all means the daemon never consumed anything (every drain acks).
            history_may_be_compacted = oldest_ephemeral_seq is not None and seq < oldest_ephemeral_seq
            spooled = client_msg_id in acked_ids or client_msg_id in pending_ids or history_may_be_compacted
            self.put(client_msg_id, seq, spooled=spooled)
            seeded_count += 1
        self.seeded = True
        return seeded_count
