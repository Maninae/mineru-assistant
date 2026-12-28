"""Passphrase gate for the Mineru web app (defense-in-depth over tailnet).

The gate is ON iff macOS Keychain holds the install's passphrase hash:
service `<account>-webapp-passphrase-hash` under `<account>` (the
PASSPHRASE_KEYCHAIN_* env, else MINERU_KEYCHAIN_ACCOUNT, else `mineru` on the
default root; a non-default root with neither refuses to start). Absent → gate OFF, byte-identical to today's open-
on-tailnet behavior (option A). Present → every request outside a small
exempt set requires a valid `mineru_unlock` bearer-token cookie.

Everything in this module is fail-closed: any Keychain read error, any
token-store read error, any cookie-parse ambiguity while the gate is
enabled → deny. The one Keychain access site is `read_passphrase_hash_from_keychain`;
that fixed-service, fixed-account subprocess call is the app's ENTIRE
Keychain surface.

Rate-limit / lockout for `POST /api/unlock`:
  - Global (single passphrase, single user) — not per-IP. Tailnet IPs are
    trusted-ish and easily spoofed; per-IP throttling here is theatre.
  - Persisted to disk (state/unlock-lockout.json, 0600) so a restart does
    not reset an active brute-force window.
  - OWASP-style exponential backoff after a small grace period, capped ~1h.
  - Every failed attempt (including malformed body / wrong shape) counts.

Python 3.9-compatible (system /usr/bin/python3 is 3.9.6). Stdlib only.
"""

import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# `lib/` sits beside `app/` in the engine clone (same anchoring as feeds.py).
_ENGINE_CLONE_ROOT = str(Path(__file__).resolve().parent.parent)
if _ENGINE_CLONE_ROOT not in sys.path:
    sys.path.insert(0, _ENGINE_CLONE_ROOT)
from lib.keychain_account import (  # noqa: E402
    KeychainAccountUnresolved,
    require_keychain_account,
    webapp_passphrase_service,
)

from config import (
    STATE_DIR,
    TAILNET_HOSTNAME,
    UNLOCK_COOKIE_MAX_AGE_SECONDS,
    UNLOCK_COOKIE_NAME,
    UNLOCK_LOCKOUT_PATH,
    UNLOCK_TOKEN_STORE_MAX_ENTRIES,
    UNLOCK_TOKENS_PATH,
)
import webapp_gate_mode


logger = logging.getLogger(__name__)


# --- Keychain wiring (single fixed service; do not add other lookups) --------

# Service/account default to the framework namespace; a downstream install can
# point at its own Keychain items via PASSPHRASE_KEYCHAIN_{SERVICE,ACCOUNT}.
# Still exactly ONE Keychain lookup — the env only renames it, never widens it.
# Fails closed: under a non-default MINERU_HOME with no account in the env, the
# web app refuses to start rather than gate on the default install's hash.
try:
    PASSPHRASE_KEYCHAIN_ACCOUNT = require_keychain_account(
        "webapp passphrase gate", env_var="PASSPHRASE_KEYCHAIN_ACCOUNT"
    )
except KeychainAccountUnresolved as unresolved:
    raise SystemExit(f"error: {unresolved}") from None
PASSPHRASE_KEYCHAIN_SERVICE = os.environ.get(
    "PASSPHRASE_KEYCHAIN_SERVICE"
) or webapp_passphrase_service(PASSPHRASE_KEYCHAIN_ACCOUNT)
SECURITY_BINARY = "/usr/bin/security"
KEYCHAIN_READ_TIMEOUT_SECONDS = 5

# --- Lockout parameters (OWASP-style exponential backoff, capped ~1h) --------

# The first N failures cost nothing, so a fat-finger doesn't lock the operator
# out of their own house. After that, the window grows 5s → 10s → 20s → … up to 1h.
LOCKOUT_FAILURES_BEFORE_BACKOFF = 3
LOCKOUT_BASE_SECONDS = 5
LOCKOUT_MAX_SECONDS = 60 * 60

# --- On-disk file mode: owner rw only ----------------------------------------

FILE_MODE_0600 = stat.S_IRUSR | stat.S_IWUSR

# --- Passphrase / token sanity caps ------------------------------------------

# A submitted passphrase longer than this is refused up front — long inputs
# only slow the SHA-256 pass down; nothing legitimate is 4KB.
MAX_PASSPHRASE_LENGTH = 512

# Timing-uniformity fillers. Every /api/unlock rejection path (bad JSON,
# wrong shape, missing/oversized passphrase, torn-out Keychain) collapses
# to these dummies so the hash pipeline runs to completion in every case —
# wrong-passphrase and bad-shape then take the same path/time and no timing
# oracle leaks "reached hash compare" vs "rejected at parse". The dummies
# never match a real hash (SHA-256("\x00"*32) is not the sixty-four-zero
# hex string), so a validity check on the outcome still gates access.
DUMMY_PASSPHRASE_FOR_TIMING_UNIFORMITY = "\x00" * 32
DUMMY_HASH_FOR_TIMING_UNIFORMITY = "0" * 64
# Random tokens via `secrets.token_urlsafe(32)` are 43 chars of [A-Za-z0-9_-].
# Cap at 128 to accept future rotations to a wider token while rejecting a
# pathological cookie-jam.
MAX_TOKEN_LENGTH = 128
TOKEN_ALLOWED_CHARS = frozenset(string.ascii_letters + string.digits + "-_")
HEX_CHARS = frozenset(string.hexdigits.lower())
SHA256_HEX_LENGTH = 64

# --- Startup cache -----------------------------------------------------------

# `is_gate_enabled()` reads this after the one-time startup probe. Re-probable
# by calling `refresh_gate_state()` (useful for tests; production doesn't need
# it since /api/unlock re-reads the hash from Keychain fresh on every call).
GATE_LOCK = threading.RLock()
GATE_ENABLED_CACHE: Optional[bool] = None


# --- Errors ------------------------------------------------------------------

class GateReadError(Exception):
    """Keychain read failed in a way we can't distinguish from tampering.

    Callers must fail-closed: for the startup probe, treat as gate ON (so we
    do not accidentally serve open on a Keychain outage). For POST /api/unlock,
    treat as an authentication failure (deny) — never leak the error text.
    """


# --- Keychain access ---------------------------------------------------------

def read_passphrase_hash_from_keychain() -> Optional[str]:
    """Return the SHA-256 hex hash from Keychain, or None if the item is absent.

    Returns:
        - str (lowercased 64-char hex) — passphrase hash exists, gate is ON.
        - None — item authoritatively not found in Keychain, gate is OFF.

    Raises:
        GateReadError — Keychain call failed in an ambiguous way (system error,
        malformed hash, unexpected exit). Callers must fail-closed on this.

    - This is the app's ONLY Keychain access. Do not add other service names.
    - Hardcoded service/account guards against arg-injection or scope creep.
    - The subprocess never receives user input; there is nothing to escape.
    """
    try:
        result = subprocess.run(
            [
                SECURITY_BINARY,
                "find-generic-password",
                "-a", PASSPHRASE_KEYCHAIN_ACCOUNT,
                "-s", PASSPHRASE_KEYCHAIN_SERVICE,
                "-w",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_READ_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as subprocess_error:
        raise GateReadError("keychain subprocess failed") from subprocess_error

    if result.returncode == 0:
        candidate = result.stdout.strip().lower()
        if len(candidate) != SHA256_HEX_LENGTH:
            raise GateReadError("hash wrong length")
        if any(char not in HEX_CHARS for char in candidate):
            raise GateReadError("hash not hex")
        return candidate

    # Any non-zero exit that names "could not be found" is authoritatively
    # absent (item does not exist). Every other non-zero exit is ambiguous —
    # keychain locked, permission denied, malformed argv — and must fail loud.
    stderr_lower = (result.stderr or "").lower()
    if "could not be found" in stderr_lower:
        return None
    raise GateReadError(f"security exit {result.returncode}")


# --- Gate on/off cache -------------------------------------------------------

def probe_gate_at_startup() -> bool:
    """Read the Keychain once and cache whether the gate is on.

    Called from server startup. Fail-closed: if Keychain reads are broken we
    turn the gate ON, so we don't accidentally serve open on a keychain-locked
    boot. (POST /api/unlock will also deny in that state — user has to fix
    Keychain before the app is usable, which is the right posture for this.)
    """
    global GATE_ENABLED_CACHE
    with GATE_LOCK:
        mode = webapp_gate_mode.configured_mode()
        if mode == webapp_gate_mode.MODE_OFF:
            # The operator's choice (contract #12): no Keychain read at all, chat runs without the gate.
            GATE_ENABLED_CACHE = False
            logger.info("passphrase-gate: OFF by config (tailnet is the boundary)")
            return False
        try:
            hash_hex = read_passphrase_hash_from_keychain()
        except GateReadError as gate_error:
            logger.error(
                "passphrase-gate: keychain read failed at startup (%s); failing closed (gate ON, unlocks will fail)",
                gate_error,
            )
            GATE_ENABLED_CACHE = True
            return True
        enabled = hash_hex is not None
        if not enabled and mode == webapp_gate_mode.MODE_ON:
            logger.critical(
                "passphrase-gate: %s=on but no passphrase hash in the Keychain; failing closed "
                "(gate ON, every unlock fails, chat unreachable)", webapp_gate_mode.GATE_MODE_ENV,
            )
            GATE_ENABLED_CACHE = True
            return True
        GATE_ENABLED_CACHE = enabled
        logger.info("passphrase-gate: %s", "ENABLED" if enabled else "disabled (option A)")
        return enabled


def is_gate_enabled() -> bool:
    """Fast-path read of the cached gate state.

    Safe to call on every request. If the startup probe hasn't run yet
    (imports before main()), fail-closed and probe on the spot. Always False
    when the operator turned the gate off (`MINERU_WEBAPP_PASSPHRASE_GATE=off`).
    """
    if webapp_gate_mode.is_gate_off_by_config():
        return False
    with GATE_LOCK:
        if GATE_ENABLED_CACHE is None:
            return probe_gate_at_startup()
        return GATE_ENABLED_CACHE


def chat_allowed() -> bool:
    """May the web chat routes run (contract #19)? Gate on (the dispatcher checks the cookie), or off by config.

    `auto` with no hash (option A) keeps chat off: an unconfigured install never serves an open AI session.
    """
    return webapp_gate_mode.is_gate_off_by_config() or is_gate_enabled()


def refresh_gate_state() -> bool:
    """Re-probe the Keychain; return the new gate state.

    Useful for tests and for a future "reload without restart" hook. Not
    called from the request path — production re-reads the hash freshly
    inside the unlock handler, not here.
    """
    global GATE_ENABLED_CACHE
    with GATE_LOCK:
        GATE_ENABLED_CACHE = None
        return probe_gate_at_startup()


# --- Atomic writer (shared shape with seen_ledger.save_ledger) ---------------

def atomic_write_json_600(target: Path, data) -> None:
    """Write `data` as JSON to `target` atomically, then chmod 600.

    Same-directory NamedTemporaryFile → fsync → os.replace. Any writer crash
    mid-write leaves the previous good file intact.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(STATE_DIR),
        prefix=target.stem + ".",
        suffix=".tmp",
        delete=False,
    )
    try:
        json.dump(data, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    finally:
        tmp.close()
    os.chmod(tmp.name, FILE_MODE_0600)
    os.replace(tmp.name, target)


# --- Token store (disk is the source; keys are SHA-256 hex, never raw tokens) --

def hash_unlock_token(token: str) -> str:
    """SHA-256 hex of a remember-device token: the only form ever written to disk."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_token_shape_valid(token) -> bool:
    """A presented cookie value is a non-empty, bounded, url-safe string."""
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        return False
    return all(char in TOKEN_ALLOWED_CHARS for char in token)


def load_token_store() -> Dict[str, float]:
    """Load {sha256_hex(token): expiry_epoch}, pruning expired and malformed entries.

    - Legacy raw-token keys (anything not 64 lowercase hex) are dropped, so a
      store written before hashing simply re-locks those devices once.
    - Fail-closed: read/parse error -> empty dict. A missing file is normal.
    """
    with GATE_LOCK:
        if not UNLOCK_TOKENS_PATH.exists():
            return {}
        try:
            with open(UNLOCK_TOKENS_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as read_error:
            logger.warning("unlock-tokens.json unreadable, treating as empty: %s", type(read_error).__name__)
            return {}
        if not isinstance(data, dict):
            logger.warning("unlock-tokens.json wrong shape; discarding")
            return {}
        now = time.time()
        pruned: Dict[str, float] = {}
        for token_hash, expiry in data.items():
            if not isinstance(token_hash, str) or not isinstance(expiry, (int, float)):
                continue
            if len(token_hash) != SHA256_HEX_LENGTH or any(char not in HEX_CHARS for char in token_hash):
                continue
            if math.isfinite(float(expiry)) and float(expiry) > now:
                pruned[token_hash] = float(expiry)
        return pruned


def cap_token_store(store: Dict[str, float]) -> Dict[str, float]:
    """Keep at most UNLOCK_TOKEN_STORE_MAX_ENTRIES, evicting the soonest expiry first."""
    if len(store) <= UNLOCK_TOKEN_STORE_MAX_ENTRIES:
        return store
    newest_first = sorted(store.items(), key=lambda item: item[1], reverse=True)
    return dict(newest_first[:UNLOCK_TOKEN_STORE_MAX_ENTRIES])


def save_token_store(store: Dict[str, float]) -> None:
    """Atomic 0600 write of the (capped) hashed token store."""
    atomic_write_json_600(UNLOCK_TOKENS_PATH, cap_token_store(store))


def mint_and_store_token() -> str:
    """Generate a fresh 256-bit token, store only its hash, return the raw token (for the cookie)."""
    token = secrets.token_urlsafe(32)
    expiry_epoch = time.time() + UNLOCK_COOKIE_MAX_AGE_SECONDS
    with GATE_LOCK:
        store = load_token_store()
        store[hash_unlock_token(token)] = expiry_epoch
        save_token_store(store)
    return token


def invalidate_token(token: str) -> bool:
    """Drop `token`'s hash from the store. Returns True if it was present."""
    if not is_token_shape_valid(token):
        return False
    token_hash = hash_unlock_token(token)
    with GATE_LOCK:
        store = load_token_store()
        if token_hash not in store:
            return False
        del store[token_hash]
        save_token_store(store)
        return True


def is_token_valid(token: str) -> bool:
    """The token's hash is in the store and unexpired (loading also prunes expired entries)."""
    if not is_token_shape_valid(token):
        return False
    token_hash = hash_unlock_token(token)
    with GATE_LOCK:
        return token_hash in load_token_store()


# --- Cookie parsing ----------------------------------------------------------

def extract_unlock_cookie_value(cookie_header: Optional[str]) -> Optional[str]:
    """Pull the `mineru_unlock` value out of a raw Cookie header.

    Manual scan (not `http.cookies.SimpleCookie`) because SimpleCookie is
    lenient about attributes we don't care about and can raise on odd input
    from other cookies on the same host. We know our cookie name and shape;
    reject anything else outright.
    """
    if not cookie_header:
        return None
    for pair in cookie_header.split(";"):
        pair = pair.strip()
        if not pair:
            continue
        equals = pair.find("=")
        if equals < 0:
            continue
        name = pair[:equals].strip()
        if name != UNLOCK_COOKIE_NAME:
            continue
        value = pair[equals + 1:].strip()
        # Some clients wrap cookie values in double quotes.
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        if not value or len(value) > MAX_TOKEN_LENGTH:
            return None
        if any(char not in TOKEN_ALLOWED_CHARS for char in value):
            return None
        return value
    return None


# A request may carry several `mineru_unlock` values (a stale or planted one first, e.g. from
# another service on the same host or a narrower Path); at most this many are checked.
MAX_PRESENTED_UNLOCK_COOKIES = 32


def extract_unlock_cookie_values(cookie_headers: List[str]) -> List[str]:
    """Every well-formed `mineru_unlock` value across all Cookie headers, in order (at most MAX_PRESENTED_UNLOCK_COOKIES)."""
    values: List[str] = []
    for cookie_header in cookie_headers:
        for pair in (cookie_header or "").split(";"):
            if len(values) >= MAX_PRESENTED_UNLOCK_COOKIES:
                return values
            value = extract_unlock_cookie_value(pair)
            if value is not None:
                values.append(value)
    return values


def request_has_valid_unlock_cookie(headers) -> bool:
    """True iff ANY presented `mineru_unlock` value is a live, unexpired token (not only the first)."""
    if headers is None:
        return False
    cookie_headers = headers.get_all("Cookie") if hasattr(headers, "get_all") else [headers.get("Cookie")]
    return any(is_token_valid(token) for token in extract_unlock_cookie_values(cookie_headers or []))


# --- Loopback detection for the Secure cookie attribute ---------------------
#
# Browsers refuse to store a `Secure` cookie over plain HTTP, so if we always
# set Secure the unlock loop 200s while the cookie is silently dropped and the
# next request re-locks. Over the tailnet the app is exposed via
# `tailscale serve` (HTTPS terminated at the proxy → HTTP into 127.0.0.1:PORT),
# so the transport IS secure and Secure must stay set. Over local dev/QA the
# request comes in on `http://127.0.0.1:<port>` (or `localhost`, `[::1]`) with
# no TLS in front, and we must OMIT Secure so the cookie actually sticks.
#
# Loopback traffic never leaves the machine, so a non-Secure cookie there is
# safe. The Host header is validated by the Host-allowlist BEFORE this check,
# so `host` is already one of the allowlisted values — we just strip the port
# and ask "is the hostname a loopback name?".

LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

# Self-enforcing invariant: the tailnet host must never be loopback-shaped, or
# cookie_secure_for_host would drop Secure for the real HTTPS deployment. If a
# future tailnet rename lands on a loopback name, fail loudly at import, not at
# the first cookie mint. (Security-audit hardening, 2026-08-19.)
assert TAILNET_HOSTNAME not in LOOPBACK_HOSTNAMES, (
    f"TAILNET_HOSTNAME {TAILNET_HOSTNAME!r} must not be a loopback name"
)


def cookie_secure_for_host(host: Optional[str]) -> bool:
    """True iff a Set-Cookie for this request Host should carry `Secure`.

    - Loopback (`127.0.0.1`, `localhost`, `[::1]`, `::1`, optionally with a
      trailing `:port`) → False. Traffic is not network-observable, and
      Secure would otherwise trap plain-HTTP loopback in an unlock loop.
    - Anything else (the tailnet name served over HTTPS by `tailscale serve`)
      → True.
    - Empty / None / unrecognized → True (fail-safe: keep Secure on).

    Assumes `host` has already passed the Host-allowlist check upstream, so
    the only inputs seen in production are `127.0.0.1:<port>`,
    `localhost:<port>`, or the configured `TAILNET_HOSTNAME`.
    """
    if not host:
        return True
    normalized = host.strip().lower()
    if not normalized:
        return True
    # Bracketed IPv6 literal (e.g. `[::1]:5195`) — keep the brackets in the
    # hostname so `[::1]` matches the allowlist entry cleanly, and split the
    # optional `:port` after the closing bracket.
    if normalized.startswith("["):
        bracket_end = normalized.find("]")
        if bracket_end < 0:
            return True   # malformed; fail-safe.
        hostname = normalized[: bracket_end + 1]
    else:
        # Bare IPv4 / hostname: strip everything from the first colon onward.
        hostname = normalized.split(":", 1)[0]
    return hostname not in LOOPBACK_HOSTNAMES


def build_unlock_set_cookie_header(token: str, host: Optional[str] = None) -> str:
    """The Set-Cookie value for a successful unlock.

    Always HttpOnly (XSS can't read), SameSite=Strict (CSRF-resistant),
    Path=/, Max-Age from MINERU_WEBAPP_UNLOCK_DAYS (default 90 days). The `Secure` attribute is CONDITIONAL on `host`
    via `cookie_secure_for_host`: on for the tailnet (HTTPS), off for
    loopback (plain HTTP dev/QA — browsers otherwise drop Secure cookies).
    Default `host=None` keeps Secure on, so an accidental omission
    fails safe.
    """
    return _build_cookie_header(token=token, max_age=UNLOCK_COOKIE_MAX_AGE_SECONDS, host=host)


def build_unlock_clear_cookie_header(host: Optional[str] = None) -> str:
    """Set-Cookie value that clears the client's cookie (used by /api/lock).

    Mirrors `build_unlock_set_cookie_header`'s Secure decision so a clear
    over loopback (dev/QA) isn't silently discarded by the browser.
    """
    return _build_cookie_header(token="", max_age=0, host=host)


def _build_cookie_header(token: str, max_age: int, host: Optional[str]) -> str:
    """Shared Set-Cookie assembly for set and clear (Secure toggles on host)."""
    secure_attr = "; Secure" if cookie_secure_for_host(host) else ""
    return (
        f"{UNLOCK_COOKIE_NAME}={token}"
        f"; Path=/"
        f"; Max-Age={max_age}"
        "; HttpOnly"
        f"{secure_attr}"
        "; SameSite=Strict"
    )


# --- Constant-time passphrase compare ----------------------------------------

def verify_passphrase(submitted_passphrase: str, expected_hash_hex: str) -> bool:
    """Constant-time compare of SHA-256(submitted) against expected hash.

    - SHA-256 is fine for a high-entropy passphrase; the real brute-force
      defense is the persistent rate-limit/lockout above.
    - `hmac.compare_digest` avoids leaking prefix-match information through
      response timing (the string-compare shortcut).
    """
    if not isinstance(submitted_passphrase, str) or not isinstance(expected_hash_hex, str):
        return False
    submitted_hash = hashlib.sha256(submitted_passphrase.encode("utf-8")).hexdigest()
    return hmac.compare_digest(
        submitted_hash.encode("ascii"),
        expected_hash_hex.lower().encode("ascii"),
    )


# --- Lockout tracker (persistent, global) ------------------------------------

# A failure whose write to unlock-lockout.json failed: still counted (fail closed), merged into
# every read until a later write lands. Guarded by GATE_LOCK.
UNSAVED_LOCKOUT_STATE: Optional[Dict[str, float]] = None
# The lockout file as it was when the floor was recorded: None (absent) or its mtime.
UNSAVED_LOCKOUT_FILE_SEEN: Optional[float] = None
# A lockout file that exists but cannot be read answers 429 with this Retry-After (fail closed).
LOCKOUT_UNREADABLE_RETRY_SECONDS = 5


def lockout_file_mtime() -> Optional[float]:
    """The lockout file's mtime, or None when it does not exist (or cannot be stat'ed)."""
    try:
        return os.stat(str(UNLOCK_LOCKOUT_PATH)).st_mtime
    except OSError:
        return None


def remember_unsaved_lockout(state: Dict[str, float]) -> None:
    """Caller holds GATE_LOCK. Keep `state` in memory, with the file as it is right now."""
    global UNSAVED_LOCKOUT_STATE, UNSAVED_LOCKOUT_FILE_SEEN
    UNSAVED_LOCKOUT_STATE, UNSAVED_LOCKOUT_FILE_SEEN = state, lockout_file_mtime()


def drop_expired_floor_after_operator_reset(file_mtime: Optional[float]) -> None:
    """Caller holds GATE_LOCK and has just read the file cleanly (`file_mtime` None: no file).

    The in-memory floor goes once its window has expired AND the file changed since the floor was
    recorded (it appeared, disappeared, or was rewritten: the operator's reset). A file that is
    exactly as it was (absent, or the same old mtime) because writes still fail keeps the floor,
    so failures keep accumulating and opening windows.
    """
    global UNSAVED_LOCKOUT_STATE
    if UNSAVED_LOCKOUT_STATE is None or UNSAVED_LOCKOUT_STATE.get("locked_until", 0.0) > time.time():
        return
    if file_mtime != UNSAVED_LOCKOUT_FILE_SEEN:
        UNSAVED_LOCKOUT_STATE = None


def merge_unsaved_lockout(state: Dict[str, float]) -> Dict[str, float]:
    """`state` floored by a failure whose write did not land (element-wise max)."""
    if UNSAVED_LOCKOUT_STATE is None:
        return state
    merged = dict(state)
    for key in ("fail_count", "locked_until"):
        merged[key] = max(state.get(key, 0.0), UNSAVED_LOCKOUT_STATE.get(key, 0.0))
    return merged


def load_lockout_state() -> Dict[str, float]:
    """Return {fail_count, locked_until_epoch}, floored by any failure whose write failed.

    Missing or corrupt file → both zero (an operator deleting the file is the documented reset).
    A file that exists but cannot be READ (EMFILE, EACCES, ...) adds `"unreadable": True`, which
    `current_lockout_retry_after` answers with a 429: fail closed, never "not locked".

    Every coercion is guarded so a hand-edited (or intentionally poisoned)
    state file — non-numeric strings, `Infinity`, NaN — resets that field to
    zero instead of raising through the dispatcher as a 500. This mirrors
    the per-item skip pattern used in `load_token_store`.
    """
    with GATE_LOCK:
        zeros = {"fail_count": 0.0, "locked_until": 0.0}
        try:
            with open(UNLOCK_LOCKOUT_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                file_mtime = os.fstat(fh.fileno()).st_mtime
        except FileNotFoundError:
            drop_expired_floor_after_operator_reset(None)
            return merge_unsaved_lockout(zeros)
        except OSError as read_error:
            logger.warning("unlock-lockout.json unreadable (%s): failing closed", type(read_error).__name__)
            return dict(merge_unsaved_lockout(zeros), unreadable=True)
        except (json.JSONDecodeError, UnicodeDecodeError) as decode_error:
            logger.warning("unlock-lockout.json corrupt, resetting: %s", type(decode_error).__name__)
            return merge_unsaved_lockout(zeros)
        drop_expired_floor_after_operator_reset(file_mtime)
        if not isinstance(data, dict):
            return merge_unsaved_lockout(zeros)
        return merge_unsaved_lockout({
            "fail_count": coerce_finite_float(data.get("fail_count"), 0.0),
            "locked_until": coerce_finite_float(data.get("locked_until"), 0.0),
        })


def coerce_finite_float(value, default: float) -> float:
    """Best-effort float coercion that keeps the caller on the happy path.

    Returns `default` on any of:
      - value is None
      - float(value) raises (ValueError, TypeError)
      - the result is NaN or ±inf (comparisons against `now` would be
        undefined and can create a permanent "always locked" state)
    """
    if value is None:
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def save_lockout_state(state: Dict[str, float]) -> None:
    """Atomic 0600 write of the lockout state."""
    atomic_write_json_600(UNLOCK_LOCKOUT_PATH, state)


def compute_lockout_seconds(fail_count: int) -> int:
    """OWASP-style exponential backoff:  no lockout for the first
    LOCKOUT_FAILURES_BEFORE_BACKOFF failures; then LOCKOUT_BASE_SECONDS * 2^k.
    Capped at LOCKOUT_MAX_SECONDS (~1h) so a very stubborn attacker can't
    inflate a single window past that.
    """
    if fail_count <= LOCKOUT_FAILURES_BEFORE_BACKOFF:
        return 0
    exponent = fail_count - LOCKOUT_FAILURES_BEFORE_BACKOFF - 1
    if exponent > 30:  # 2**30 seconds is already huge; avoid overflow.
        return LOCKOUT_MAX_SECONDS
    seconds = LOCKOUT_BASE_SECONDS * (2 ** exponent)
    return min(seconds, LOCKOUT_MAX_SECONDS)


def current_lockout_retry_after() -> Optional[int]:
    """If a lockout is active, return Retry-After seconds; else None.

    Called FIRST inside /api/unlock, before any hash work, so a locked-out
    caller doesn't get to keep spending compute (or timing-leak the compare).

    Defense in depth: `load_lockout_state` already sanitizes NaN/inf via
    `coerce_finite_float`, but recheck here so a future refactor that swaps
    the loader can't quietly reintroduce an "always locked" state.
    """
    with GATE_LOCK:
        state = load_lockout_state()
        if state.get("unreadable"):
            return LOCKOUT_UNREADABLE_RETRY_SECONDS
        locked_until = state.get("locked_until", 0.0)
        if not isinstance(locked_until, (int, float)) or not math.isfinite(locked_until):
            return None
        now = time.time()
        if locked_until > now:
            # +1 so the client doesn't wake up microseconds early and retry
            # into the tail end of the window; keeps responses "round" too.
            return int(locked_until - now) + 1
        return None


def record_failed_unlock() -> Tuple[int, int]:
    """Bump the failure counter, apply the new lockout window if we cross it.

    Returns (new_fail_count, applied_lockout_seconds). `applied_lockout_seconds`
    is 0 during the grace period (attempts 1..N), positive once backoff kicks in.
    """
    global UNSAVED_LOCKOUT_STATE
    with GATE_LOCK:
        loaded = load_lockout_state()
        state = {"fail_count": loaded.get("fail_count", 0.0), "locked_until": loaded.get("locked_until", 0.0)}
        new_count = int(state["fail_count"]) + 1
        state["fail_count"] = float(new_count)
        lockout_seconds = compute_lockout_seconds(new_count)
        if lockout_seconds > 0:
            state["locked_until"] = time.time() + lockout_seconds
        if loaded.get("unreadable"):
            # The file's real count is unknown: never overwrite it with a lower one. Count in memory.
            logger.error("unlock-lockout.json unreadable; failure counted in memory, file left as is")
            remember_unsaved_lockout(state)
            return new_count, lockout_seconds
        try:
            save_lockout_state(state)
        except OSError as write_error:
            # Still counted: kept in memory and merged into every read until a write lands.
            logger.error("unlock-lockout.json write failed (%s); failure counted in memory", type(write_error).__name__)
            remember_unsaved_lockout(state)
        else:
            UNSAVED_LOCKOUT_STATE = None
        return new_count, lockout_seconds


def reset_lockout() -> None:
    """Clear failure count + lockout window. Called on a successful unlock."""
    global UNSAVED_LOCKOUT_STATE
    with GATE_LOCK:
        UNSAVED_LOCKOUT_STATE = None
        try:
            save_lockout_state({"fail_count": 0.0, "locked_until": 0.0})
        except OSError as write_error:
            logger.error("unlock-lockout.json reset write failed (%s)", type(write_error).__name__)
