"""Claude Code transcripts as evidence: is this subagent finished, was its answer delivered?

Python 3.9 compatible, read-only. Format facts (checked against real transcripts, CC 2.1.358):
- Rows after the last message (`attachment`, `api-request`, `data-flow-records`, ...) are
  bookkeeping; only `assistant` and `user` rows count.
- A finished subagent's last message is an assistant row with stop_reason end_turn and no
  tool_use (or a SubagentHandback call, which delivers the report through a tool).
- The parent learns of it through a `<task-notification>` naming the agent id. A
  `queue-operation` row only says it was queued; any other row carrying it means delivered.
"""

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from recovery_doctor.settings import NO_AUTO_RESUME_MARKER, OUTBOUND_TOOL_NAMES, OUTBOUND_TOOL_PATTERNS

HANDBACK_TOOL = "SubagentHandback"
FINAL_STOP_REASONS = ("end_turn", "stop_sequence")
NOTIFICATION = re.compile(r"<task-notification>(.*?)(?:</task-notification>|$)", re.DOTALL)
NOTIFIED_TASK = re.compile(r"<task-id>([\w-]+)</task-id>")
NOTIFIED_TOOL_USE = re.compile(r"<tool-use-id>([\w-]+)</tool-use-id>")
NOTIFIED_STATUS = re.compile(r"<status>(\w+)</status>")


@dataclass
class AgentTranscript:
    """What one subagent transcript says."""

    finished: bool = False
    last_message_ts: Optional[float] = None
    cwd: str = ""
    opted_out: bool = False
    used_outbound_tool: bool = False
    tool_text: str = ""


@dataclass
class Notification:
    """One task notification seen in a parent transcript."""

    ts: float
    status: str
    delivered: bool


@dataclass
class SessionRecord:
    """Notifications by task id and by tool-use id, plus background shell commands."""

    notifications: Dict[str, List[Notification]] = field(default_factory=dict)
    shell_tasks: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def parse_ts(text: Any) -> Optional[float]:
    """ISO 8601 UTC ("...Z") to a timestamp."""
    if not isinstance(text, str):
        return None
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def iter_rows(path: Path, needles: Optional[List[str]] = None) -> Iterator[Dict[str, Any]]:
    """Parsed object rows; with `needles`, only lines containing one are parsed (files reach 70 MB)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if needles and not any(needle in line for needle in needles):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


def content_blocks(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The message's content as blocks (plain text becomes one text block)."""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def is_final_message(row: Dict[str, Any]) -> bool:
    """True when this row ends the subagent's work (an API error row does too: the parent is told)."""
    if row.get("type") != "assistant":
        return False
    if row.get("isApiErrorMessage"):
        return True
    tool_names = [block.get("name") for block in content_blocks(row) if block.get("type") == "tool_use"]
    if tool_names:
        return HANDBACK_TOOL in tool_names
    message = row.get("message")
    return isinstance(message, dict) and message.get("stop_reason") in FINAL_STOP_REASONS


def is_outbound(block: Dict[str, Any]) -> bool:
    """True for a tool call that sends or deletes something outside this machine."""
    name = str(block.get("name") or "")
    if any(re.search(pattern, name) for pattern in OUTBOUND_TOOL_NAMES):
        return True
    tool_input = block.get("input")
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
    return any(re.search(pattern, command) for pattern in OUTBOUND_TOOL_PATTERNS)


def read_agent_transcript(path: Path) -> AgentTranscript:
    """Fold the whole transcript into the facts the doctor needs."""
    facts = AgentTranscript()
    tool_texts = []  # type: List[str]
    handed_back = False
    for row in iter_rows(path):
        if row.get("type") not in ("assistant", "user"):
            continue
        if isinstance(row.get("cwd"), str):
            facts.cwd = row["cwd"]
        facts.last_message_ts = parse_ts(row.get("timestamp")) or facts.last_message_ts
        for block in content_blocks(row):
            if block.get("type") == "text" and row["type"] == "user" and NO_AUTO_RESUME_MARKER in str(block.get("text")):
                facts.opted_out = True
            elif block.get("type") == "tool_use":
                facts.used_outbound_tool = facts.used_outbound_tool or is_outbound(block)
                tool_texts.append(json.dumps(block.get("input"), ensure_ascii=False))
        final = is_final_message(row)
        # The tool_result of a handback is a user row; the report was still delivered.
        is_tool_result = row["type"] == "user" and any(
            block.get("type") == "tool_result" for block in content_blocks(row))
        facts.finished = final or (handed_back and is_tool_result)
        handed_back = final and any(block.get("name") == HANDBACK_TOOL for block in content_blocks(row))
    facts.tool_text = "\n".join(tool_texts)
    return facts


def read_session(path: Path) -> SessionRecord:
    """Notifications and background shell commands from one parent transcript."""
    record = SessionRecord()
    for row in iter_rows(path, ["<task-notification>", "run_in_background", "backgroundTaskId"]):
        ts = parse_ts(row.get("timestamp")) or 0.0
        if row.get("type") in ("api-request", "api-request-blob"):
            continue  # a copy of messages recorded elsewhere, without their own timestamps
        collect_notifications(record, row, ts)
        collect_shell_tasks(record, row, ts)
    return record


def row_text(row: Dict[str, Any]) -> str:
    """Text of a row that can carry a notification (queue operations, user messages, attachments)."""
    if row.get("type") == "user":
        return "\n".join(str(block.get("text") or "") for block in content_blocks(row) if block.get("type") == "text")
    if row.get("type") == "queue-operation":
        return str(row.get("content") or "")
    if row.get("type") == "attachment":
        attachment = row.get("attachment")
        return str(attachment.get("prompt") or attachment.get("content") or "") if isinstance(attachment, dict) else ""
    return ""


def collect_notifications(record: SessionRecord, row: Dict[str, Any], ts: float) -> None:
    """File every notification in the row under its task id and its tool-use id."""
    for body in NOTIFICATION.findall(row_text(row)):
        status = NOTIFIED_STATUS.search(body)
        if status is None:
            continue
        entry = Notification(ts, status.group(1), row.get("type") != "queue-operation")
        for found in (NOTIFIED_TASK.search(body), NOTIFIED_TOOL_USE.search(body)):
            if found:
                record.notifications.setdefault(found.group(1), []).append(entry)


def collect_shell_tasks(record: SessionRecord, row: Dict[str, Any], ts: float) -> None:
    """Bash calls started with run_in_background, keyed by tool-use id."""
    if row.get("type") != "assistant":
        return
    for block in content_blocks(row):
        tool_input = block.get("input")
        if block.get("type") != "tool_use" or block.get("name") != "Bash" or not isinstance(tool_input, dict):
            continue
        if tool_input.get("run_in_background") is True:
            record.shell_tasks[str(block.get("id"))] = {
                "ts": ts, "description": str(tool_input.get("description") or ""),
                "command": str(tool_input.get("command") or "")}
