"""Bad-token blocking for the `/secret` form: per source device, with a global block as the backstop.

Pure functions over the token-state dict that lib/secret_tokens.py loads and saves under its flock; this
module does no I/O. Callers hold the lock.

Source identity: the web app passes the client's tailnet IP from `X-Forwarded-For`. `tailscale serve`
(1.106, `addProxyForwardedHeaders`) SETS that header to the TCP peer's address, and Go's ReverseProxy in
Rewrite mode drops any inbound `X-Forwarded-*` first, so a tailnet client cannot forge or append to it
(verified live: three forged lines arrived as the one real address). A process on the Mac itself can
reach the loopback port directly and send any header: it can cause the global block, or block (and name)
one chosen device.

- BAD_TOKEN_LIMIT misses from one device inside BAD_TOKEN_WINDOW_SECONDS block that device for
  BLOCK_SECONDS: every token from it is refused, valid ones included.
- Global block (everyone, and minting) for BLOCK_SECONDS when: the source is unknown (no header, several
  headers, not an IP) and reaches the limit; GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES devices got blocked inside
  the window; or GLOBAL_BAD_TOKEN_LIMIT misses arrived in the window from any mix of sources.
- While blocked, attempts are refused before any token lookup: nothing is consumed, counted, or extended.
  The count starts fresh when a block begins.
- Every block that begins alerts (a scope can only re-block once its BLOCK_SECONDS are over, so that is at
  most four alerts an hour per device, or for everyone). Each block carries its cause (BLOCK_REASON_*).
- Blocks persist in the state file, expire on their own, and `clear_all_blocks` lifts them by hand. A block
  read back from the file never runs longer than BLOCK_SECONDS from now (a hand-edited far-future value).
- Device keys: the caller maps both tailnet addresses of a node to one key (lib/tailnet_devices.py), so a
  dual-stack device is one device.
"""

import ipaddress
import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

BAD_TOKEN_LIMIT = 10
BAD_TOKEN_WINDOW_SECONDS = 900
BLOCK_SECONDS = 900
GLOBAL_BAD_TOKEN_LIMIT = 30
GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES = 3
MAX_TRACKED_SOURCES = 50
UNKNOWN_SOURCE_KEY = "unknown"
GLOBAL_BLOCK_SCOPE = "everyone"
BLOCK_REASON_DEVICE = "device"
BLOCK_REASON_UNKNOWN_SOURCE = "unknown"
BLOCK_REASON_MANY_DEVICES = "many-devices"
BLOCK_REASON_MANY_MISSES = "many-misses"
BLOCK_REASON_STATE_UNREADABLE = "state-unreadable"  # set by secret_tokens when the state file is broken
BLOCK_REASONS = (
    BLOCK_REASON_DEVICE,
    BLOCK_REASON_UNKNOWN_SOURCE,
    BLOCK_REASON_MANY_DEVICES,
    BLOCK_REASON_MANY_MISSES,
    BLOCK_REASON_STATE_UNREADABLE,
)


@dataclass(frozen=True)
class BlockEvent:
    """A block that just began. `scope` is a device key (IP) or GLOBAL_BLOCK_SCOPE; `reason` a BLOCK_REASON_*."""

    scope: str
    blocked_until: float
    reason: str
    alert_due: bool = True


@dataclass(frozen=True)
class ActiveBlocks:
    """Blocks in force now: the global one (or None) and per-device ones (IP -> until)."""

    global_until: Optional[float]
    devices: Dict[str, float]


def is_finite_number(value: object) -> bool:
    """A real, finite int/float (JSON can carry NaN and Infinity; a hand-edited state file must not)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def source_key(source: Optional[str]) -> str:
    """The device key for a request: its IP in canonical form, or UNKNOWN_SOURCE_KEY."""
    if not isinstance(source, str):
        return UNKNOWN_SOURCE_KEY
    try:
        return str(ipaddress.ip_address(source.strip()))
    except ValueError:
        return UNKNOWN_SOURCE_KEY


def recent_stamps(stamps: object, now: float) -> List[float]:
    if not isinstance(stamps, list):
        return []
    return [stamp for stamp in stamps if is_finite_number(stamp) and now - BAD_TOKEN_WINDOW_SECONDS < stamp <= now]


def capped_block_until(value: object, now: float) -> Optional[float]:
    """A stored block end, never later than one block period from now; None when malformed."""
    return min(value, now + BLOCK_SECONDS) if is_finite_number(value) else None


def normalize_block_state(state: Dict, parsed: Dict, now: float) -> None:
    """Copy the block fields from a parsed state file into `state`, dropping anything malformed."""
    state["blocked_until"] = capped_block_until(parsed.get("blocked_until"), now)
    state["blocked_reason"] = parsed.get("blocked_reason") if parsed.get("blocked_reason") in BLOCK_REASONS else None
    state["global_bad_attempts"] = [stamp for stamp in parsed.get("global_bad_attempts", []) if is_finite_number(stamp)] \
        if isinstance(parsed.get("global_bad_attempts"), list) else []
    sources: Dict[str, Dict] = {}
    if isinstance(parsed.get("sources"), dict):
        for key, entry in parsed["sources"].items():
            if not isinstance(entry, dict) or (key != UNKNOWN_SOURCE_KEY and source_key(key) != key):
                continue
            sources[key] = {
                "bad_attempts": [stamp for stamp in entry.get("bad_attempts", []) if is_finite_number(stamp)]
                if isinstance(entry.get("bad_attempts"), list) else [],
                "blocked_until": capped_block_until(entry.get("blocked_until"), now),
                "blocked_at": entry["blocked_at"] if is_finite_number(entry.get("blocked_at")) else None,
            }
    state["sources"] = sources


def global_block_until(state: Dict, now: float) -> Optional[float]:
    until = state.get("blocked_until")
    return until if is_finite_number(until) and until > now else None


def is_blocked(state: Dict, key: str, now: float, aliases: Sequence[str] = ()) -> bool:
    """Blocked globally, as `key`, or under any alias (the device's other addresses, the raw address).

    Aliases matter when a block began while the address-to-device lookup was down and so sits under a raw
    address rather than the node key.
    """
    if global_block_until(state, now) is not None:
        return True
    for candidate in (key,) + tuple(aliases):
        until = state.get("sources", {}).get(candidate, {}).get("blocked_until") if candidate else None
        if is_finite_number(until) and until > now:
            return True
    return False


def active_blocks(state: Dict, now: float) -> ActiveBlocks:
    devices = {
        key: entry["blocked_until"] for key, entry in state.get("sources", {}).items()
        if key != UNKNOWN_SOURCE_KEY and is_finite_number(entry.get("blocked_until")) and entry["blocked_until"] > now
    }
    return ActiveBlocks(global_until=global_block_until(state, now), devices=devices)


def clear_all_blocks(state: Dict) -> None:
    """Lift every block and forget every count (the documented manual reset)."""
    state["blocked_until"] = None
    state["blocked_reason"] = None
    state["global_bad_attempts"] = []
    state["sources"] = {}


def prune_sources(state: Dict, now: float) -> None:
    """Drop idle unblocked devices; keep at most MAX_TRACKED_SOURCES (blocked ones last to go)."""
    kept = {}
    for key, entry in state.get("sources", {}).items():
        entry["bad_attempts"] = recent_stamps(entry.get("bad_attempts"), now)
        blocked = is_finite_number(entry.get("blocked_until")) and entry["blocked_until"] > now
        recently_blocked = is_finite_number(entry.get("blocked_at")) and now - entry["blocked_at"] < BAD_TOKEN_WINDOW_SECONDS
        if entry["bad_attempts"] or blocked or recently_blocked:
            kept[key] = entry
    if len(kept) > MAX_TRACKED_SOURCES:
        def keep_priority(item):
            key, entry = item
            blocked = is_finite_number(entry.get("blocked_until")) and entry["blocked_until"] > now
            last_seen = max(entry["bad_attempts"] + [entry.get("blocked_at") or 0])
            return (blocked, last_seen)
        kept = dict(sorted(kept.items(), key=keep_priority)[-MAX_TRACKED_SOURCES:])
    state["sources"] = kept


def start_block(state: Dict, scope: str, reason: str, now: float) -> BlockEvent:
    """Record a block on `scope` (every block alerts)."""
    blocked_until = now + BLOCK_SECONDS
    if scope == GLOBAL_BLOCK_SCOPE:
        state["blocked_until"] = blocked_until
        state["blocked_reason"] = reason
        state["global_bad_attempts"] = []
        for entry in state["sources"].values():
            entry["bad_attempts"] = []
    else:
        entry = state["sources"][scope]
        entry["blocked_until"] = blocked_until
        entry["blocked_at"] = now
        entry["bad_attempts"] = []
    return BlockEvent(scope=scope, blocked_until=blocked_until, reason=reason)


def record_bad_attempt(state: Dict, key: str, now: float) -> Optional[BlockEvent]:
    """Count one miss from `key` (caller checked it is not blocked). Returns the block it started, if any."""
    prune_sources(state, now)
    entry = state["sources"].setdefault(key, {"bad_attempts": [], "blocked_until": None, "blocked_at": None})
    entry["bad_attempts"].append(now)
    state["global_bad_attempts"] = recent_stamps(state.get("global_bad_attempts"), now) + [now]
    if len(entry["bad_attempts"]) >= BAD_TOKEN_LIMIT:
        if key == UNKNOWN_SOURCE_KEY:
            return start_block(state, GLOBAL_BLOCK_SCOPE, BLOCK_REASON_UNKNOWN_SOURCE, now)
        device_event = start_block(state, key, BLOCK_REASON_DEVICE, now)
        recently_blocked_devices = [
            other for other_key, other in state["sources"].items()
            if other_key != UNKNOWN_SOURCE_KEY and is_finite_number(other.get("blocked_at"))
            and now - other["blocked_at"] < BAD_TOKEN_WINDOW_SECONDS
        ]
        if len(recently_blocked_devices) >= GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES:
            return start_block(state, GLOBAL_BLOCK_SCOPE, BLOCK_REASON_MANY_DEVICES, now)
        return device_event
    if len(state["global_bad_attempts"]) >= GLOBAL_BAD_TOKEN_LIMIT:
        return start_block(state, GLOBAL_BLOCK_SCOPE, BLOCK_REASON_MANY_MISSES, now)
    return None
