#!/usr/bin/env python3
"""Claude Code hook for SubagentStart / SubagentStop: one ledger line per event.

Python 3.9 compatible, standalone on purpose (no package imports, so a broken doctor can never
break a session). Reads the hook payload on stdin, appends to cache/recovery/subagents.jsonl.

- ALWAYS exits 0 and prints nothing: on SubagentStop, exit 2 or a JSON `decision` would keep the
  subagent running, and stdout from SubagentStart can be injected into its context.
- The payload carries ids and the session's cwd only. Description, shape, and the opt-out marker
  come from the transcript folder and may not be on disk yet at start, so a missing value is
  simply left out; the doctor reads those files again when it needs them.
- Never stores prompts, messages, or the final answer.
"""

import datetime
import json
import os
import sys
from pathlib import Path

NO_AUTO_RESUME_MARKER = "[no-auto-resume]"
EVENTS = {"SubagentStart": "start", "SubagentStop": "stop"}
PROMPT_READ_BYTES = 400_000
DESCRIPTION_MAX_CHARS = 120


def agent_files(payload):
    """(transcript, meta) paths of this subagent."""
    explicit = payload.get("agent_transcript_path")
    if isinstance(explicit, str) and explicit:
        transcript = Path(os.path.expanduser(explicit))
    else:
        session = Path(os.path.expanduser(str(payload.get("transcript_path") or "")))
        name = str(payload["agent_id"])
        name = name if name.startswith("agent-") else "agent-" + name
        transcript = session.with_suffix("") / "subagents" / (name + ".jsonl")
    return transcript, transcript.with_suffix(".meta.json")


def read_meta(meta_file):
    """The subagent's meta.json, or {}."""
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def prompt_opts_out(transcript):
    """True/False from the first transcript line (the spawning prompt); None when not on disk yet."""
    try:
        with open(transcript, "r", encoding="utf-8", errors="replace") as handle:
            first_line = handle.readline(PROMPT_READ_BYTES)
    except OSError:
        return None
    return NO_AUTO_RESUME_MARKER in first_line if first_line else None


def build_line(payload, now):
    """The ledger line for one payload, or None when it is not a subagent event."""
    event = EVENTS.get(payload.get("hook_event_name"))
    agent_id = payload.get("agent_id")
    if event is None or not isinstance(agent_id, str) or not agent_id:
        return None
    line = {"ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "event": event,
            "agent_id": agent_id[len("agent-"):] if agent_id.startswith("agent-") else agent_id,
            "session_id": str(payload.get("session_id") or "")}
    if event == "stop":
        line["result"] = "completed"
        return line
    transcript, meta_file = agent_files(payload)
    meta = read_meta(meta_file)
    line["cwd"] = str(payload.get("cwd") or "")
    line["agent_type"] = str(payload.get("agent_type") or "")
    if meta.get("description"):
        line["description"] = str(meta["description"])[:DESCRIPTION_MAX_CHARS]
    if meta.get("requestShape"):
        line["shape"] = str(meta["requestShape"])
    opts_out = prompt_opts_out(transcript)
    if opts_out is not None:
        line["auto_resume"] = not opts_out
    return line


def append_line(ledger, line):
    """One O_APPEND write, so concurrent hooks cannot interleave; fsync so a power cut keeps it."""
    ledger.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(str(ledger), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(descriptor, (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main():
    """Best effort from start to finish."""
    try:
        payload = json.loads(sys.stdin.read())
        line = build_line(payload, datetime.datetime.now(datetime.timezone.utc))
        if line is not None:
            home = Path(os.environ.get("MINERU_HOME") or str(Path.home() / ".mineru"))
            append_line(home / "cache" / "recovery" / "subagents.jsonl", line)
    except BaseException:  # noqa: B902 - a hook must never fail a session
        pass
    return 0


if __name__ == "__main__":
    main()
    sys.exit(0)
