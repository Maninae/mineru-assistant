"""Tell the AI session what was just delivered to the owner, through the chat daemon's inject queue.

- A brief leaves a pointer (path + TLDR), never its full text; a one-liner is mirrored whole.
- Happens once per message, after at least one surface delivered it, never once per surface.

Python 3.9, stdlib only.
"""

import datetime
import json
import os
import re
import sys
from pathlib import Path
from typing import List

from lib.outbound.routing import workspace_root
from lib.tldr import extract_tldr_line

# The daemon parses this stem (its INJECT_TIMESTAMP_FORMAT); change both together. Kept as a literal:
# importing the daemon here would let one of its bugs stop every delivery.
INJECT_STEM_FORMAT = "%Y%m%dT%H%M%S"
TRIAGE_BRIEF_PREFIX = "triage-"


def inject_queue_dir() -> Path:
    """`MINERU_INJECT_QUEUE_DIR` (set per profile), else the workspace's own queue."""
    return Path(os.environ.get("MINERU_INJECT_QUEUE_DIR") or str(workspace_root() / "cache" / "inject-queue"))


def find_companion_data_files(brief_path: Path) -> List[Path]:
    """Return machine-readable sidecar files a brief drops next to itself.

    Convention: a brief `foo-YYYY-MM-DD.md` may ship structured data as
    `foo-YYYY-MM-DD-*.json` in the same directory (e.g. inbox triage writes
    `triage-YYYY-MM-DD-ids.json`, the thread-id manifest a later "clear" reply
    acts on). Surfacing these in the pointer is what lets a follow-up reply be
    executed against real data instead of reconstructed by hand.
    """
    return sorted(brief_path.parent.glob(f"{brief_path.stem}-*.json"))


def build_inject_pointer(label: str, brief_path: Path, content: str, delivered_via: str = "Telegram") -> str:
    """The queue payload for a delivered brief.

    The session reads the file at the path when the conversation needs more than the TLDR, and any
    companion data file before acting on a follow-up reply.
    """
    lines = [
        f"A scheduled brief (`{label}`) was delivered to the operator via {delivered_via} "
        "(the full text is there).",
        f"Full brief on disk: {brief_path.resolve()}",
        f"TLDR: {extract_tldr_line(content)}",
    ]
    companions = find_companion_data_files(brief_path)
    if companions:
        joined = ", ".join(str(companion.resolve()) for companion in companions)
        lines.append(
            f"Structured data alongside it: {joined} — machine-readable; read this "
            "before acting on any follow-up reply about this brief (e.g. \"clear\")."
        )
    lines.append("Read the file if the conversation needs details beyond the TLDR.")
    return "\n".join(lines)


def warn_if_triage_manifest_missing(brief_path: Path) -> None:
    """A triage brief without its `*-ids.json` leaves a later "clear" reply nothing to act on."""
    if brief_path.stem.startswith(TRIAGE_BRIEF_PREFIX) and not find_companion_data_files(brief_path):
        print(f"WARNING: {brief_path.name} delivered with no companion *-ids.json manifest: "
              "a 'clear' reply will have no thread IDs to act on.", file=sys.stderr)


def enqueue_for_session(label: str, content: str) -> None:
    """Drop one file into the inject queue; the daemon adds it to the session's context."""
    queue_dir = inject_queue_dir()
    queue_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime(INJECT_STEM_FORMAT)
    safe_label = re.sub(r"[^A-Za-z0-9_-]", "_", label)
    (queue_dir / f"{stamp}-{safe_label}.json").write_text(
        json.dumps({"label": label, "content": content}, ensure_ascii=False), encoding="utf-8")


def enqueue_after_delivery(label: str, content: str) -> None:
    """`enqueue_for_session` that never raises: failing now would make the caller send again."""
    try:
        enqueue_for_session(label, content)
    except OSError as queue_error:
        print(f"session inject failed (non-fatal): {type(queue_error).__name__}", file=sys.stderr)
