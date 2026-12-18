"""One-time tokens for the `/secret` store flow, shared by the minting CLI and the web app.

The Telegram `/secret <name>` command (scripts/secret_command/) mints a token and sends the operator a
link; the web app (app/secret_store_endpoint.py) checks it and, on a successful Keychain write, burns it.
Both sides go through `SecretTokenStore`, the only code that reads or writes the token state.

- The raw token (256 bits, `secrets.token_urlsafe(32)`) never touches disk: the state file holds its
  SHA-256, the bound secret name, the expiry, and whether the name already had a value.
- State lives in one 0600 JSON file inside a 0700 dir (`<home>/cache/secret-command/`); every read-modify-
  write runs under an exclusive `flock` on a sibling lock file, so the CLI and the web app never race.
- Checking a token (`check`) never consumes it, so link prefetchers cannot burn a link. Only `redeem` does,
  and only when the caller's write succeeded.
- Unknown, malformed, expired and used tokens are indistinguishable to callers (all `None`).
- Hard block on bad tokens (rules in lib/secret_block_state.py): too many misses block the source device,
  or everyone, for a fixed period; a blocked request is refused before any lookup (nothing consumed,
  counted, or extended) and a global block also refuses minting (SecretFormBlocked). Taps on the
  operator's own dead links (used, expired, cancelled by a re-mint, or pushed out by the cap, within the
  last RETIRED_TOKEN_MEMORY_SECONDS) are plain misses that do not count.
- A state file that exists but cannot be read or parsed fails closed: its tokens are dropped and the form
  is blocked for everyone for BLOCK_SECONDS (logged); the next write replaces it. A missing file is a fresh
  start.

Python 3.9-compatible (runs under /usr/bin/python3). Stdlib only.
"""

import errno
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence

from lib.secret_block_state import (  # noqa: F401 - re-exported for callers and tests
    BAD_TOKEN_LIMIT,
    BAD_TOKEN_WINDOW_SECONDS,
    BLOCK_REASON_DEVICE,
    BLOCK_REASON_MANY_DEVICES,
    BLOCK_REASON_MANY_MISSES,
    BLOCK_REASON_STATE_UNREADABLE,
    BLOCK_REASON_UNKNOWN_SOURCE,
    BLOCK_REASONS,
    BLOCK_SECONDS,
    GLOBAL_BAD_TOKEN_LIMIT,
    GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES,
    GLOBAL_BLOCK_SCOPE,
    MAX_TRACKED_SOURCES,
    ActiveBlocks,
    BlockEvent,
    active_blocks,
    clear_all_blocks,
    global_block_until,
    is_blocked,
    is_finite_number,
    normalize_block_state,
    record_bad_attempt,
    source_key,
)

logger = logging.getLogger(__name__)

SECRET_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")  # token_urlsafe(32) is exactly 43 chars
TOKEN_HASH_PATTERN = re.compile(r"[0-9a-f]{64}")
TOKEN_ENTROPY_BYTES = 32
TOKEN_TTL_SECONDS = 600
MAX_PENDING_TOKENS = 5
MAX_RETIRED_TOKENS_REMEMBERED = 20
# A dead link stays "known" for as long as it could still be tapped from chat and land in a counting window.
RETIRED_TOKEN_MEMORY_SECONDS = TOKEN_TTL_SECONDS + BAD_TOKEN_WINDOW_SECONDS
STATE_DIR_MODE = 0o700
STATE_FILE_MODE = 0o600
STATE_FILE_NAME = "pending-tokens.json"
LOCK_FILE_NAME = "pending-tokens.lock"
STATE_FORMAT_VERSION = 4
UNREADABLE_BLOCK_EVENT_KEY = "_unreadable_block_event"  # in-memory only; never written
TRANSIENT_OPEN_ERRNOS = {errno.EMFILE, errno.ENFILE, errno.EINTR, errno.EAGAIN, errno.ENOMEM}


def is_valid_secret_name(name: object) -> bool:
    """Same rule as scripts/store-secret.sh and scripts/serve-secret.py."""
    return isinstance(name, str) and SECRET_NAME_PATTERN.fullmatch(name) is not None


def default_state_dir(mineru_home: Path) -> Path:
    """Where the CLI and the web app both look for the token state."""
    return mineru_home / "cache" / "secret-command"


def hash_token(raw_token: str) -> str:
    """Hex SHA-256 of the raw token: what the state file stores instead of the token."""
    return hashlib.sha256(raw_token.encode("ascii")).hexdigest()


class SecretFormBlocked(Exception):
    """Minting refused: the form is blocked for everyone until `blocked_until` (epoch s), for `reason` (BLOCK_REASON_*)."""

    def __init__(self, blocked_until: float, reason: Optional[str]) -> None:
        super().__init__("the /secret form is blocked for everyone")
        self.blocked_until = blocked_until
        self.reason = reason


@dataclass(frozen=True)
class PendingSecret:
    """What a valid token grants: the right to store exactly one value under `name`."""

    name: str
    replaces_existing: bool
    expires_at: float


@dataclass(frozen=True)
class TokenCheck:
    """Outcome of `check`.

    - `pending` is set when the token is live and the source is not blocked.
    - `blocked` is True when the request was refused because its source (or everyone) is blocked.
    - `block_started` is the block this miss began, if any.
    """

    pending: Optional[PendingSecret]
    blocked: bool = False
    block_started: Optional[BlockEvent] = None


@dataclass(frozen=True)
class RedeemResult:
    """Outcome of `redeem`.

    - `pending` is set only when the token was valid AND the write succeeded (the token is now gone).
    - `token_valid` is True when the token matched, even if the write failed (the token survives).
    - `blocked` / `block_started` as in TokenCheck.
    """

    pending: Optional[PendingSecret]
    token_valid: bool
    blocked: bool = False
    block_started: Optional[BlockEvent] = None


class SecretTokenStore:
    """Mint, check and redeem one-time tokens. Stateless between calls: every call re-reads the file."""

    def __init__(self, state_dir: Path, clock: Callable[[], float] = time.time) -> None:
        self.state_dir = Path(state_dir)
        self.clock = clock

    # --- Public API -------------------------------------------------------------------------------

    def mint(self, name: str, replaces_existing: bool) -> str:
        """Create a token for `name` and return it (the only time the raw token exists).

        - Any earlier pending token for the same name is invalidated.
        - Pending tokens are capped at MAX_PENDING_TOKENS; the oldest go first.
        - Raises SecretFormBlocked during a global block (a link would only 404).
        """
        if not is_valid_secret_name(name):
            raise ValueError("invalid secret name")
        raw_token = secrets.token_urlsafe(TOKEN_ENTROPY_BYTES)
        now = self.clock()
        with self.locked_state() as state:
            # Raise only after the state is written back: a fail-closed read must replace the broken file now,
            # or every later mint would re-read it and start a fresh block.
            blocked_until = global_block_until(state, now)
            blocked_reason = state.get("blocked_reason")
            state.pop(UNREADABLE_BLOCK_EVENT_KEY, None)
            if blocked_until is None:
                self.add_pending(state, name, raw_token, replaces_existing, now)
        if blocked_until is not None:
            raise SecretFormBlocked(blocked_until, blocked_reason)
        return raw_token

    def add_pending(self, state: Dict, name: str, raw_token: str, replaces_existing: bool, now: float) -> None:
        """Store the new token's hash, retiring the name's previous link and anything past the cap."""
        self.retire_expired(state, now)
        pending = []
        for entry in state["pending"]:
            if entry["name"] == name:
                self.remember_retired(state, entry["token_sha256"], now)
            else:
                pending.append(entry)
        pending.append({
            "name": name,
            "token_sha256": hash_token(raw_token),
            "expires_at": now + TOKEN_TTL_SECONDS,
            "replaces_existing": bool(replaces_existing),
        })
        for evicted in pending[:-MAX_PENDING_TOKENS]:
            self.remember_retired(state, evicted["token_sha256"], now)
        state["pending"] = pending[-MAX_PENDING_TOKENS:]

    def check(self, raw_token: object, source: Optional[str] = None, aliases: Sequence[str] = ()) -> TokenCheck:
        """Report what the token grants WITHOUT consuming it; a miss counts against `source` (a device key).

        `aliases` (the device's other addresses and the raw one) are checked for a block, never counted.
        """
        now = self.clock()
        key = source_key(source)
        alias_keys = tuple(source_key(alias) for alias in aliases)
        with self.locked_state() as state:
            unreadable_event = state.pop(UNREADABLE_BLOCK_EVENT_KEY, None)
            if is_blocked(state, key, now, alias_keys):
                return TokenCheck(pending=None, blocked=True, block_started=unreadable_event)
            entry = self.find_entry(state, raw_token, now)
            if entry is None:
                return TokenCheck(pending=None, block_started=self.record_miss(state, raw_token, key, now))
            return TokenCheck(pending=self.entry_to_pending(entry))

    def redeem(self, raw_token: object, write_value: Callable[[PendingSecret], bool], source: Optional[str] = None,
               aliases: Sequence[str] = ()) -> RedeemResult:
        """Run `write_value` for the token's name and burn the token only if it returned True.

        The lock is held across the block check, the write and the burn, so a block that lands meanwhile
        cannot be raced and two concurrent redeems of one token cannot both write.
        """
        now = self.clock()
        key = source_key(source)
        alias_keys = tuple(source_key(alias) for alias in aliases)
        with self.locked_state() as state:
            unreadable_event = state.pop(UNREADABLE_BLOCK_EVENT_KEY, None)
            if is_blocked(state, key, now, alias_keys):
                return RedeemResult(pending=None, token_valid=False, blocked=True, block_started=unreadable_event)
            entry = self.find_entry(state, raw_token, now)
            if entry is None:
                return RedeemResult(pending=None, token_valid=False, block_started=self.record_miss(state, raw_token, key, now))
            pending_secret = self.entry_to_pending(entry)
            if not write_value(pending_secret):
                return RedeemResult(pending=None, token_valid=True)
            state["pending"] = [other for other in state["pending"] if other is not entry]
            self.remember_retired(state, entry["token_sha256"], now)
            return RedeemResult(pending=pending_secret, token_valid=True)

    def active_blocks(self) -> ActiveBlocks:
        """Blocks in force now (for the minting CLI's reply)."""
        now = self.clock()
        with self.locked_state() as state:
            state.pop(UNREADABLE_BLOCK_EVENT_KEY, None)
            return active_blocks(state, now)

    def clear_blocks(self) -> bool:
        """Lift every block and forget every bad-token count. True when it also replaced a broken state file."""
        with self.locked_state() as state:
            repaired = state.pop(UNREADABLE_BLOCK_EVENT_KEY, None) is not None
            clear_all_blocks(state)
        return repaired

    # --- State helpers (callers hold the lock) ----------------------------------------------------

    def live_entries(self, state: Dict, now: float) -> List[Dict]:
        """Pending entries that are well-formed and unexpired."""
        live = []
        for entry in state.get("pending", []):
            if not isinstance(entry, dict):
                continue
            if not is_valid_secret_name(entry.get("name")):
                continue
            if not isinstance(entry.get("token_sha256"), str) or TOKEN_HASH_PATTERN.fullmatch(entry["token_sha256"]) is None:
                continue
            expires_at = entry.get("expires_at")
            if not is_finite_number(expires_at) or expires_at <= now:
                continue
            live.append(entry)
        return live

    def live_retired(self, state: Dict, now: float) -> List[Dict]:
        """Hashes of links used or expired recently, kept so tapping one again is not counted as an attack."""
        return [
            entry for entry in state.get("retired", [])
            if isinstance(entry, dict) and isinstance(entry.get("token_sha256"), str)
            and TOKEN_HASH_PATTERN.fullmatch(entry["token_sha256"]) is not None
            and is_finite_number(entry.get("forget_at")) and entry["forget_at"] > now
        ]

    def remember_retired(self, state: Dict, token_sha256: str, now: float) -> None:
        state["retired"] = (self.live_retired(state, now) + [{
            "token_sha256": token_sha256,
            "forget_at": now + RETIRED_TOKEN_MEMORY_SECONDS,
        }])[-MAX_RETIRED_TOKENS_REMEMBERED:]

    def retire_expired(self, state: Dict, now: float) -> None:
        """Drop expired and malformed pending entries; remember the expired ones' hashes."""
        live = self.live_entries(state, now)
        for entry in state.get("pending", []):
            if entry not in live and isinstance(entry, dict) and isinstance(entry.get("token_sha256"), str) \
                    and TOKEN_HASH_PATTERN.fullmatch(entry["token_sha256"]) is not None:
                self.remember_retired(state, entry["token_sha256"], now)
        state["pending"] = live

    def find_entry(self, state: Dict, raw_token: object, now: float) -> Optional[Dict]:
        """The live entry whose hash matches, compared in constant time against every entry."""
        self.retire_expired(state, now)
        if not isinstance(raw_token, str) or TOKEN_PATTERN.fullmatch(raw_token) is None:
            return None
        candidate_hash = hash_token(raw_token)
        match = None
        for entry in state["pending"]:
            if hmac.compare_digest(entry["token_sha256"], candidate_hash):
                match = entry
        return match

    def is_recently_retired(self, state: Dict, raw_token: object, now: float) -> bool:
        if not isinstance(raw_token, str) or TOKEN_PATTERN.fullmatch(raw_token) is None:
            return False
        candidate_hash = hash_token(raw_token)
        return any(hmac.compare_digest(entry["token_sha256"], candidate_hash) for entry in self.live_retired(state, now))

    def entry_to_pending(self, entry: Dict) -> PendingSecret:
        return PendingSecret(
            name=entry["name"],
            replaces_existing=bool(entry.get("replaces_existing")),
            expires_at=float(entry["expires_at"]),
        )

    def record_miss(self, state: Dict, raw_token: object, key: str, now: float) -> Optional[BlockEvent]:
        """Count one bad attempt against `key`, unless it replays one of the operator's own dead links."""
        if self.is_recently_retired(state, raw_token, now):
            return None
        return record_bad_attempt(state, key, now)

    # --- File handling ----------------------------------------------------------------------------

    def ensure_state_dir(self) -> None:
        """Create the dir 0700; refuse a symlink or a dir owned by someone else."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        dir_stat = os.lstat(str(self.state_dir))
        if stat.S_ISLNK(dir_stat.st_mode) or not stat.S_ISDIR(dir_stat.st_mode):
            raise PermissionError("secret token dir is not a plain directory")
        if dir_stat.st_uid != os.getuid():
            raise PermissionError("secret token dir is owned by another user")
        os.chmod(str(self.state_dir), STATE_DIR_MODE)

    @contextmanager
    def locked_state(self) -> Iterator[Dict]:
        """Yield the parsed state under an exclusive flock; write it back atomically on clean exit."""
        self.ensure_state_dir()
        lock_path = self.state_dir / LOCK_FILE_NAME
        lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, STATE_FILE_MODE)
        try:
            os.fchmod(lock_fd, STATE_FILE_MODE)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            state = self.read_state(self.clock())
            yield state
            self.write_state(state)
        finally:
            os.close(lock_fd)  # closing the fd releases the flock

    def read_state(self, now: float) -> Dict:
        """Parsed state. Missing file: empty. Unreadable or malformed file: empty plus a global block."""
        state: Dict = {"version": STATE_FORMAT_VERSION, "pending": [], "retired": []}
        normalize_block_state(state, {}, now)
        state_path = self.state_dir / STATE_FILE_NAME
        try:
            state_fd = os.open(str(state_path), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return state
        except OSError as open_error:
            if open_error.errno in TRANSIENT_OPEN_ERRNOS:
                raise  # out of descriptors or interrupted: retryable, never a reason to drop links or block
            return self.fail_closed(state, now, "unreadable (errno %s)" % open_error.errno)
        try:
            with os.fdopen(state_fd, "r", encoding="utf-8") as state_file:
                parsed = json.load(state_file)
        except (OSError, ValueError, RecursionError) as parse_error:
            return self.fail_closed(state, now, "not valid JSON (%s)" % type(parse_error).__name__)
        if not isinstance(parsed, dict):
            return self.fail_closed(state, now, "not a JSON object")
        for list_key in ("pending", "retired"):
            if isinstance(parsed.get(list_key), list):
                state[list_key] = parsed[list_key]
        normalize_block_state(state, parsed, now)
        return state

    def fail_closed(self, state: Dict, now: float, why: str) -> Dict:
        """A broken state file must not lift blocks: drop its tokens and block everyone for one period.

        The caller writes the state back, replacing the broken file, so the block expires normally; the
        one-off event (not persisted) lets the caller that found it raise the alert.
        """
        logger.warning("secret token state %s; blocking the /secret form for everyone for %d s", why, BLOCK_SECONDS)
        state["blocked_until"] = now + BLOCK_SECONDS
        state["blocked_reason"] = BLOCK_REASON_STATE_UNREADABLE
        state[UNREADABLE_BLOCK_EVENT_KEY] = BlockEvent(
            scope=GLOBAL_BLOCK_SCOPE, blocked_until=now + BLOCK_SECONDS, reason=BLOCK_REASON_STATE_UNREADABLE)
        return state

    def write_state(self, state: Dict) -> None:
        """Atomic same-dir temp file (0600) + os.replace."""
        state_path = self.state_dir / STATE_FILE_NAME
        temp_path = self.state_dir / ("." + STATE_FILE_NAME + "." + secrets.token_hex(6) + ".tmp")
        temp_fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, STATE_FILE_MODE)
        try:
            with os.fdopen(temp_fd, "w", encoding="utf-8") as temp_file:
                json.dump({key: value for key, value in state.items() if not key.startswith("_")}, temp_file)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(str(temp_path), str(state_path))
        except BaseException:
            try:
                os.unlink(str(temp_path))
            except OSError:
                pass
            raise
