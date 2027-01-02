"""Facade over the workspace's outbound layer for `mineru telegram photo`.

The verb keeps its own Telegram request, so it asks here whether Telegram is on, and hands the other
surfaces their copy afterwards. The layer (`lib/outbound`) is not part of the installed package, so
both go through the workspace's commands: `bin/outbound` and `scripts/outbound_copy.py`.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any, List, Optional

from mineru_cli.wrappers._profile_env import profile_env_for_ctx

TELEGRAM_SURFACE = "telegram"
# `outbound is-on` exits with this for "off"; every other failure means "could not tell".
SURFACE_OFF_EXIT_CODE = 3
SWITCH_TIMEOUT_SECONDS = 15
COPY_TIMEOUT_SECONDS = 130   # a photo send returns within 120 s


def run_workspace_command(relative_path: str, args: List[str], ctx: Optional[Any], timeout: float) -> Optional[int]:
    """Run `<workspace>/<relative_path> args`; its exit code, or None when it could not run.

    stdout is dropped: the verb's own stdout is one JSON document.
    """
    env = profile_env_for_ctx(ctx) or dict(os.environ)
    workspace = Path(env.get("MINERU_HOME") or str(Path.home() / ".mineru"))
    try:
        return subprocess.run(["/usr/bin/python3", str(workspace / relative_path), *args], check=False, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=timeout).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None


def telegram_is_off(source: str, ctx: Optional[Any] = None) -> bool:
    """True only when the owner's switches say so; an unreadable answer never blocks a send."""
    exit_code = run_workspace_command("bin/outbound", ["is-on", TELEGRAM_SURFACE, "--source", source], ctx,
                                      SWITCH_TIMEOUT_SECONDS)
    return exit_code == SURFACE_OFF_EXIT_CODE


def copy_photo_to_other_surfaces(path: Path, caption: Optional[str], text_format: str, source: str,
                                 ctx: Optional[Any] = None) -> bool:
    """Put a photo Telegram already took on the other surfaces; False when that failed."""
    args = ["--already-on", TELEGRAM_SURFACE, "--source", source, f"--photo={path}", f"--caption={caption or ''}",
            "--format", text_format]
    return run_workspace_command("scripts/outbound_copy.py", args, ctx, COPY_TIMEOUT_SECONDS) == 0
