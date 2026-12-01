"""Keychain account resolution with a loud fallback, shared by scripts and the web app.

Python 3.9 compatible (scripts run under /usr/bin/python3): stdlib only, no
`X | None`.

Every rendered plist and the install's `.claude/settings.json` export
`MINERU_KEYCHAIN_ACCOUNT`, so the `"mineru"` fallback only fires when a process
was started outside both. On a machine with one install that fallback is
right. When `MINERU_HOME` points at some OTHER root, the fallback would read
the default install's bot token and chat id, so `resolve_keychain_account`
logs a warning naming the consumer instead of falling back silently.
"""

import logging
import os
from typing import Mapping, Optional

DEFAULT_KEYCHAIN_ACCOUNT = "mineru"
KEYCHAIN_ACCOUNT_ENV_VAR = "MINERU_KEYCHAIN_ACCOUNT"
MINERU_HOME_ENV_VAR = "MINERU_HOME"
DEFAULT_ROOT_DIRNAME = ".mineru"

# One naming rule for the web app's two Keychain slots, shared by the web app
# plist, set-passphrase.sh, gen-vapid.py, push_send.py and unlock_gate.py.
# With the default account these are the names every existing install uses.
WEBPUSH_VAPID_SERVICE_SUFFIX = "-webpush-vapid-private"
WEBAPP_PASSPHRASE_SERVICE_SUFFIX = "-webapp-passphrase-hash"


class KeychainAccountUnresolved(RuntimeError):
    """No Keychain account in the env while MINERU_HOME names a non-default root."""


def webpush_vapid_service(account: str) -> str:
    """Keychain service holding the Web Push VAPID private key for `account`."""
    return account + WEBPUSH_VAPID_SERVICE_SUFFIX


def webapp_passphrase_service(account: str) -> str:
    """Keychain service holding the web app passphrase hash for `account`."""
    return account + WEBAPP_PASSPHRASE_SERVICE_SUFFIX

logger = logging.getLogger(__name__)


def default_install_root() -> str:
    """The root a single-install machine uses: `~/.mineru`."""
    return os.path.join(os.path.expanduser("~"), DEFAULT_ROOT_DIRNAME)


def is_non_default_install(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when `MINERU_HOME` is set and names a root other than `~/.mineru`."""
    env = os.environ if environ is None else environ
    home = env.get(MINERU_HOME_ENV_VAR)
    if not home:
        return False
    return os.path.realpath(home) != os.path.realpath(default_install_root())


def resolve_keychain_account(
    consumer: str,
    env_var: str = KEYCHAIN_ACCOUNT_ENV_VAR,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Return the Keychain account `consumer` should use.

    Args:
        consumer: short name for the warning ("deliver-output", "push_send").
        env_var: the variable that carries the account (most callers use
            `MINERU_KEYCHAIN_ACCOUNT`; the web app's passphrase gate has its own).
        environ: env view (tests); defaults to `os.environ`.
    Returns:
        The env value when set, else `"mineru"`.

    - The warning fires only on the fallback AND only when `MINERU_HOME`
      names a non-default root, so a single-install machine stays quiet.
    """
    env = os.environ if environ is None else environ
    value = env.get(env_var)
    if value:
        return value
    if is_non_default_install(env):
        logger.warning(
            "%s: %s is unset while MINERU_HOME=%s is not the default install; "
            "falling back to Keychain account %r, which belongs to the default "
            "install. Start this process from its install's plist or root so "
            "%s is exported.",
            consumer,
            env_var,
            env.get(MINERU_HOME_ENV_VAR),
            DEFAULT_KEYCHAIN_ACCOUNT,
            env_var,
        )
    return DEFAULT_KEYCHAIN_ACCOUNT


def require_keychain_account(
    consumer: str,
    env_var: str = KEYCHAIN_ACCOUNT_ENV_VAR,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Like `resolve_keychain_account`, but refuse instead of guessing.

    For consumers where reading the default install's item is worse than
    stopping (the 1Password relogin fill, the web app passphrase gate,
    writing a VAPID key). Falls back to `"mineru"` only when `MINERU_HOME` is
    unset or the default root.

    Raises:
        KeychainAccountUnresolved: env unset under a non-default root.
    """
    env = os.environ if environ is None else environ
    value = env.get(env_var) or env.get(KEYCHAIN_ACCOUNT_ENV_VAR)
    if value:
        return value
    if is_non_default_install(env):
        raise KeychainAccountUnresolved(
            "%s: %s (or %s) is unset while MINERU_HOME=%s is not the default "
            "install; refusing to fall back to the default install's Keychain "
            "account %r. Start it from its install's plist or root, or export "
            "the variable."
            % (consumer, env_var, KEYCHAIN_ACCOUNT_ENV_VAR, env.get(MINERU_HOME_ENV_VAR), DEFAULT_KEYCHAIN_ACCOUNT)
        )
    return DEFAULT_KEYCHAIN_ACCOUNT
