"""What `profile init` adds so a brand-new root installs with no hand edits.

Two pieces:
  - `starter_template_extras`: neutral values for the profile extras every
    shipped charter template references (`user_pronouns`, `user_dev_root`,
    `persona_emoji`, ...). Without them `profile install --apply` stops on the
    first unknown `{{VAR}}`. The operator edits them later; nothing here is
    personal.
  - `ensure_engine_link`: `<root>/engine` -> this checkout's `engine/`, the
    layout `default_engine_root()` expects. Created only when absent.
"""

from pathlib import Path
from typing import Any, Dict, Optional

import mineru_cli

ENGINE_LINK_NAME = "engine"
STARTER_USER_PRONOUNS = "they/them/their"
STARTER_PERSONA_KIND = "AI assistant"
STARTER_PERSONA_EMOJI = "✨"  # sparkles; any single emoji works
DEV_ROOT_DIRNAME = "Developer"


def starter_template_extras(owner_display_name: str, home: Optional[Path] = None) -> Dict[str, Any]:
    """Neutral profile extras that let every shipped template render.

    Args:
        owner_display_name: the owner's display name (becomes `user_full_name`).
        home: home folder for the path defaults; defaults to `Path.home()`.
    Returns:
        An ordered dict of extras keys to write into profile.yaml.

    - `user_dev_root` is where the daemon plist looks for the Landline repo
      (`<user_dev_root>/claude-landline`); `<home>/Developer` is the
      engine's own default for that checkout.
    - `user_claude_home` is left out on purpose: the render context derives
      it (`claude_config_dir` when set, else `<home>/.claude`).
    """
    home_dir = home if home is not None else Path.home()
    return {
        "user_full_name": owner_display_name,
        "user_pronouns": STARTER_USER_PRONOUNS,
        "user_location": "",
        "user_dev_root": str(home_dir / DEV_ROOT_DIRNAME),
        "persona_emoji": STARTER_PERSONA_EMOJI,
        "persona_origin": "",
        "persona_kind": STARTER_PERSONA_KIND,
    }


def starter_landline_config(
    *,
    keychain_account: str,
    launchd_label_prefix: str,
    profile_name: str,
    agent_name: str,
    user_name: str,
    timezone: str,
) -> Dict[str, Any]:
    """The daemon's `landline.json` identity keys for a new profile.

    Landline reads its Keychain account and launchd label prefix from this
    file (defaults `landline` / `com.landline` when absent), so a second
    install's daemon would otherwise look up the wrong bot token. Only keys
    in Landline's allowlist are written; it exits on unknown keys.
    """
    return {
        "keychain_account": keychain_account,
        "launchd_label_prefix": launchd_label_prefix,
        "profile_name": profile_name,
        "agent_name": agent_name,
        "user_name": user_name,
        "timezone": timezone,
    }


def packaged_engine_dir() -> Optional[Path]:
    """The `engine/` dir beside this checkout's `mineru_cli/`, if it ships one."""
    candidate = Path(mineru_cli.__file__).resolve().parent.parent / ENGINE_LINK_NAME
    return candidate if candidate.is_dir() else None


def ensure_engine_link(workspace_root: Path, engine_dir: Optional[Path] = None) -> Optional[str]:
    """Create `<workspace_root>/engine` pointing at the engine tree when missing.

    Args:
        workspace_root: the install root.
        engine_dir: engine tree to link; defaults to `packaged_engine_dir()`.
    Returns:
        A one-line note for the operator when a link was created, else None.

    - An existing `engine` entry (link, dir, or file) is never touched.
    - No engine tree found (a non-checkout install): returns a note telling
      the operator to set `MINERU_ENGINE_ROOT` instead.
    """
    link = workspace_root / ENGINE_LINK_NAME
    if link.exists() or link.is_symlink():
        return None
    target = engine_dir if engine_dir is not None else packaged_engine_dir()
    if target is None:
        return (
            f"note: no engine tree found to link at {link}; set MINERU_ENGINE_ROOT "
            "or pass --engine-root to `profile install`."
        )
    link.symlink_to(target)
    return f"linked {link} -> {target}"
