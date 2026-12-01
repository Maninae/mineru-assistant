"""The install's Claude Code session settings: `<root>/.claude/settings.json`.

Any `claude` session started in an install root (interactive or headless)
reads this project settings file, so its `env` block is how a session learns
WHICH install it belongs to when several share one Mac and one macOS user.
Without it an interactive session in a second root inherits nothing, and every
`"mineru"`-defaulting script reads the first install's Keychain items.

What the engine owns in the file (everything else is left alone):
  - `env` keys from `build_session_env`: `MINERU_HOME`, `MINERU_PROFILE`,
    `MINERU_KEYCHAIN_ACCOUNT`, `MINERU_INJECT_QUEUE_DIR`, the browser port and
    pid file, both label-prefix spellings, and `GOG_ACCOUNT` when the profile
    pins a Google account.
  - `claudeMdExcludes` entries from `build_claude_md_excludes`, only when the
    profile sets `claude_config_dir` (keeps `<home>/.claude/**` instructions
    from loading through the parent-directory walk).

Merge rules (`merge_session_settings`):
  - Engine keys are set to the current values; no existing key is ever
    removed, so an operator's own `env` entries and other settings survive.
  - Exclude entries are unioned in order.
  - An unparseable file or a non-object top level raises `ValueError`; the
    install never overwrites a file it cannot read.
  - When nothing would change, the existing text is returned byte-for-byte so
    a hand-formatted file is not reformatted.

Docs facts this relies on (Claude Code settings / env-vars pages):
  - a project `.claude/settings.json` `env` block applies to the session and
    its subprocesses, after the folder is trusted;
  - `CLAUDE_CONFIG_DIR` is ignored in project and local settings, so it is
    exported by the launchd plists instead and never written here.
"""

import json
from typing import Any, Dict, List, Optional

SESSION_SETTINGS_RELPATH = ".claude/settings.json"
CLAUDE_MD_EXCLUDES_KEY = "claudeMdExcludes"
ENV_KEY = "env"


def build_session_env(context: Dict[str, Any]) -> Dict[str, str]:
    """The `env` entries the engine owns, from a render context.

    Keys whose context value is absent are left out (an install rendered from
    a hand-built context without, say, `PROFILE_NAME` simply omits it).
    """
    pairs = (
        ("MINERU_HOME", "MINERU_HOME"),
        ("MINERU_PROFILE", "PROFILE_NAME"),
        ("MINERU_KEYCHAIN_ACCOUNT", "KEYCHAIN_ACCOUNT"),
        ("MINERU_INJECT_QUEUE_DIR", "MINERU_INJECT_QUEUE_DIR"),
        ("MINERU_BROWSER_PORT", "BROWSER_PORT"),
        ("MINERU_BROWSER_PID_FILE", "BROWSER_PID_FILE"),
        ("MINERU_LAUNCHD_PREFIX", "LAUNCHD_PREFIX"),
        ("GOG_ACCOUNT", "GOG_ACCOUNT"),
    )
    env: Dict[str, str] = {}
    for env_name, context_key in pairs:
        value = context.get(context_key)
        if value is None or value == "":
            continue
        env[env_name] = str(value)
    if "LAUNCHD_PREFIX" in context:
        # app/config.py and bin/restart-daemon.sh expect the trailing dot.
        env["LAUNCHD_LABEL_PREFIX"] = f"{context['LAUNCHD_PREFIX']}."
    return env


def build_claude_md_excludes(context: Dict[str, Any]) -> List[str]:
    """`claudeMdExcludes` globs, only for a profile with its own Claude config dir.

    Patterns match absolute paths (no `~` expansion), so the home folder comes
    from `USER_HOME`. Without `claude_config_dir` the install relies on the
    default `~/.claude` on purpose and nothing is excluded.
    """
    if not context.get("CLAUDE_CONFIG_DIR") or not context.get("USER_HOME"):
        return []
    home = str(context["USER_HOME"]).rstrip("/")
    return [f"{home}/.claude/**"]


def merge_session_settings(
    existing_text: Optional[str],
    env: Dict[str, str],
    claude_md_excludes: List[str],
) -> str:
    """Return the settings file text with the engine's keys merged in.

    Args:
        existing_text: current file contents, or None when absent.
        env: engine-owned `env` entries (set, never removed).
        claude_md_excludes: globs to union into `claudeMdExcludes`.
    Returns:
        The new file text (2-space JSON plus trailing newline), or
        `existing_text` unchanged when the merge changes nothing.
    Raises:
        ValueError: the existing file is not a JSON object, or its `env` /
            `claudeMdExcludes` has the wrong shape.
    """
    if existing_text is None or not existing_text.strip():
        settings: Dict[str, Any] = {}
    else:
        try:
            settings = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"{SESSION_SETTINGS_RELPATH} is not valid JSON ({exc}); fix or move "
                "it aside, the install will not overwrite a file it cannot read"
            ) from None
        if not isinstance(settings, dict):
            raise ValueError(f"{SESSION_SETTINGS_RELPATH} must hold a JSON object")
    original = json.loads(json.dumps(settings))

    current_env = settings.get(ENV_KEY, {})
    if not isinstance(current_env, dict):
        raise ValueError(f"{SESSION_SETTINGS_RELPATH}: `{ENV_KEY}` must be an object")
    merged_env = dict(current_env)
    merged_env.update(env)
    if merged_env or ENV_KEY in settings:
        settings[ENV_KEY] = merged_env

    if claude_md_excludes:
        current_excludes = settings.get(CLAUDE_MD_EXCLUDES_KEY, [])
        if not isinstance(current_excludes, list):
            raise ValueError(
                f"{SESSION_SETTINGS_RELPATH}: `{CLAUDE_MD_EXCLUDES_KEY}` must be a list"
            )
        merged_excludes = list(current_excludes)
        for pattern in claude_md_excludes:
            if pattern not in merged_excludes:
                merged_excludes.append(pattern)
        settings[CLAUDE_MD_EXCLUDES_KEY] = merged_excludes

    if existing_text is not None and settings == original:
        return existing_text
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def render_session_settings(existing_text: Optional[str], context: Dict[str, Any]) -> str:
    """`merge_session_settings` with the engine keys derived from `context`."""
    return merge_session_settings(
        existing_text,
        build_session_env(context),
        build_claude_md_excludes(context),
    )
