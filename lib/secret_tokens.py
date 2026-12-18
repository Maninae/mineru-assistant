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
- Bad-token alarm: BAD_TOKEN_LIMIT misses inside BAD_TOKEN_WINDOW_SECONDS set `limit_reached`, and
  `alert_due` at most once per BAD_TOKEN_ALERT_MIN_INTERVAL_SECONDS. Misses never block a valid token or
  minting: a 256-bit token cannot be guessed, so a block would protect nothing and would let any device
  that can reach the web app keep the operator's links dead. Taps on the operator's own dead links (used,
  expired, cancelled by a re-mint, or pushed out by the cap, within the last TOKEN_TTL_SECONDS) are plain
  misses that do not count.
- A corrupt or unreadable state file reads as "no tokens" (fail closed) and is rewritten on the next write.

Python 3.9-compatible (runs under /usr/bin/python3). Stdlib only.
"""

import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional

SECRET_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")  # token_urlsafe(32) is exactly 43 chars
TOKEN_HASH_PATTERN = re.compile(r"[0-9a-f]{64}")
TOKEN_ENTROPY_BYTES = 32
TOKEN_TTL_SECONDS = 600
MAX_PENDING_TOKENS = 5
MAX_RETIRED_TOKENS_REMEMBERED = 20
BAD_TOKEN_LIMIT = 10
BAD_TOKEN_WINDOW_SECONDS = 900
BAD_TOKEN_ALERT_MIN_INTERVAL_SECONDS = 3600
STATE_DIR_MODE = 0o700
STATE_FILE_MODE = 0o600
STATE_FILE_NAME = "pending-tokens.json"
LOCK_FILE_NAME = "pending-tokens.lock"
STATE_FORMAT_VERSION = 3


def is_valid_secret_name(name: object) -> bool:
    """Same rule as scripts/store-secret.sh and scripts/serve-secret.py."""
    return isinstance(name, str) and SECRET_NAME_PATTERN.fullmatch(name) is not None


def default_state_dir(mineru_home: Path) -> Path:
    """Where the CLI and the web app both look for the token state."""
    return mineru_home / "cache" / "secret-command"


def is_finite_number(value: object) -> bool:
    """A real, finite int/float (JSON can carry NaN and Infinity; a hand-edited state file must not)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def hash_token(raw_token: str) -> str:
    """Hex SHA-256 of the raw token: what the state file stores instead of the token."""
    return hashlib.sha256(raw_token.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class PendingSecret:
    """What a valid token grants: the right to store exactly one value under `name`."""

    name: str
    replaces_existing: bool
    expires_at: float


@dataclass(frozen=True)
class TokenCheck:
    """Outcome of `check`.

    - `pending` is set when the token is live.
    - `limit_reached` is True on the miss that reached the bad-token limit; `alert_due` when it should alert.
    """

    pending: Optional[PendingSecret]
    limit_reached: bool = False
    alert_due: bool = False


@dataclass(frozen=True)
class RedeemResult:
    """Outcome of `redeem`.

    - `pending` is set only when the token was valid AND the write succeeded (the token is now gone).
    - `token_valid` is True when the token matched, even if the write failed (the token survives).
    - `limit_reached` / `alert_due` as in TokenCheck.
    """

    pending: Optional[PendingSecret]
    token_valid: bool
    limit_reached: bool = False
    alert_due: bool = False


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
        """
        if not is_valid_secret_name(name):
            raise ValueError("invalid secret name")
        raw_token = secrets.token_urlsafe(TOKEN_ENTROPY_BYTES)
        now = self.clock()
        with self.locked_state() as state:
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
        return raw_token

    def check(self, raw_token: object) -> TokenCheck:
        """Report what the token grants WITHOUT consuming it; a miss counts as a bad attempt."""
        now = self.clock()
        with self.locked_state() as state:
            entry = self.find_entry(state, raw_token, now)
            if entry is None:
                limit_reached, alert_due = self.record_miss(state, raw_token, now)
                return TokenCheck(pending=None, limit_reached=limit_reached, alert_due=alert_due)
            return TokenCheck(pending=self.entry_to_pending(entry))

    def redeem(self, raw_token: object, write_value: Callable[[PendingSecret], bool]) -> RedeemResult:
        """Run `write_value` for the token's name and burn the token only if it returned True.

        The lock is held across the write, so two concurrent redeems of one token cannot both write.
        """
        now = self.clock()
        with self.locked_state() as state:
            entry = self.find_entry(state, raw_token, now)
            if entry is None:
                limit_reached, alert_due = self.record_miss(state, raw_token, now)
                return RedeemResult(pending=None, token_valid=False, limit_reached=limit_reached, alert_due=alert_due)
            pending_secret = self.entry_to_pending(entry)
            if not write_value(pending_secret):
                return RedeemResult(pending=None, token_valid=True)
            state["pending"] = [other for other in state["pending"] if other is not entry]
            self.remember_retired(state, entry["token_sha256"], now)
            return RedeemResult(pending=pending_secret, token_valid=True)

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
            "forget_at": now + TOKEN_TTL_SECONDS,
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

    def record_miss(self, state: Dict, raw_token: object, now: float):
        """Count one bad attempt (unless it replays a used or expired link). Returns (limit_reached, alert_due)."""
        if self.is_recently_retired(state, raw_token, now):
            return False, False
        attempts = [
            stamp for stamp in state.get("bad_attempts", [])
            if is_finite_number(stamp) and now - BAD_TOKEN_WINDOW_SECONDS < stamp <= now
        ]
        attempts.append(now)
        if len(attempts) < BAD_TOKEN_LIMIT:
            state["bad_attempts"] = attempts
            return False, False
        # Limit reached: start counting afresh; alert unless one went out within the interval.
        state["bad_attempts"] = []
        last_alert_at = state.get("last_alert_at")
        alert_due = not is_finite_number(last_alert_at) or now - last_alert_at >= BAD_TOKEN_ALERT_MIN_INTERVAL_SECONDS
        if alert_due:
            state["last_alert_at"] = now
        return True, alert_due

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
            state = self.read_state()
            yield state
            self.write_state(state)
        finally:
            os.close(lock_fd)  # closing the fd releases the flock

    def read_state(self) -> Dict:
        """Parsed state, or an empty one when the file is missing, unreadable or malformed."""
        empty_state: Dict = {"version": STATE_FORMAT_VERSION, "pending": [], "retired": [], "bad_attempts": []}
        state_path = self.state_dir / STATE_FILE_NAME
        try:
            state_fd = os.open(str(state_path), os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return empty_state
        try:
            with os.fdopen(state_fd, "r", encoding="utf-8") as state_file:
                parsed = json.load(state_file)
        except (OSError, ValueError):
            return empty_state
        if not isinstance(parsed, dict):
            return empty_state
        state = dict(empty_state)
        for list_key in ("pending", "retired", "bad_attempts"):
            if isinstance(parsed.get(list_key), list):
                state[list_key] = parsed[list_key]
        for number_key in ("last_alert_at",):
            if is_finite_number(parsed.get(number_key)):
                state[number_key] = parsed[number_key]
        return state

    def write_state(self, state: Dict) -> None:
        """Atomic same-dir temp file (0600) + os.replace."""
        state_path = self.state_dir / STATE_FILE_NAME
        temp_path = self.state_dir / ("." + STATE_FILE_NAME + "." + secrets.token_hex(6) + ".tmp")
        temp_fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, STATE_FILE_MODE)
        try:
            with os.fdopen(temp_fd, "w", encoding="utf-8") as temp_file:
                json.dump(state, temp_file)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(str(temp_path), str(state_path))
        except BaseException:
            try:
                os.unlink(str(temp_path))
            except OSError:
                pass
            raise
