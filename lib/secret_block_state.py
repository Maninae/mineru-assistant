"""Bad-token blocking for the `/secret` form: per source device, with a global block as the backstop.

Pure functions over the token-state dict that lib/secret_tokens.py loads and saves under its flock; this
module does no I/O. Callers hold the lock.

Source identity: the web app passes the client's tailnet IP from `X-Forwarded-For`. `tailscale serve`
(1.106, `addProxyForwardedHeaders`) SETS that header to the TCP peer's address, and Go's ReverseProxy in
Rewrite mode drops any inbound `X-Forwarded-*` first, so a tailnet client cannot forge or append to it
(verified live: three forged lines arrived as the one real address). A process on the Mac itself can
reach the loopback port directly and send any header; such forgery can at worst cause the global block.

- BAD_TOKEN_LIMIT misses from one device inside BAD_TOKEN_WINDOW_SECONDS block that device for
  BLOCK_SECONDS: every token from it is refused, valid ones included.
- Global block (everyone, and minting) for BLOCK_SECONDS when: the source is unknown (no header, several
  headers, not an IP) and reaches the limit; GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES devices got blocked inside
  the window; or GLOBAL_BAD_TOKEN_LIMIT misses arrived in the window from any mix of sources.
- While blocked, attempts are refused before any token lookup: nothing is consumed, counted, or extended.
  The count starts fresh when a block begins.
- A block alerts at most once per BLOCK_ALERT_MIN_INTERVAL_SECONDS per scope (a device, or everyone).
- Blocks persist in the state file, expire on their own, and `clear_all_blocks` lifts them by hand.
"""

import ipaddress
import math
from dataclasses import dataclass
from typing import Dict, List, Optional

BAD_TOKEN_LIMIT = 10
BAD_TOKEN_WINDOW_SECONDS = 900
BLOCK_SECONDS = 900
GLOBAL_BAD_TOKEN_LIMIT = 30
GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES = 3
BLOCK_ALERT_MIN_INTERVAL_SECONDS = 3600
MAX_TRACKED_SOURCES = 50
UNKNOWN_SOURCE_KEY = "unknown"
GLOBAL_BLOCK_SCOPE = "everyone"


@dataclass(frozen=True)
class BlockEvent:
    """A block that just began. `scope` is a device IP or GLOBAL_BLOCK_SCOPE."""

    scope: str
    blocked_until: float
    alert_due: bool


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


def normalize_block_state(state: Dict, parsed: Dict) -> None:
    """Copy the block fields from a parsed state file into `state`, dropping anything malformed."""
    state["blocked_until"] = parsed["blocked_until"] if is_finite_number(parsed.get("blocked_until")) else None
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
                "blocked_until": entry["blocked_until"] if is_finite_number(entry.get("blocked_until")) else None,
                "blocked_at": entry["blocked_at"] if is_finite_number(entry.get("blocked_at")) else None,
            }
    state["sources"] = sources
    alerts = parsed.get("last_alert_at")
    state["last_alert_at"] = {
        scope: stamp for scope, stamp in alerts.items() if isinstance(scope, str) and is_finite_number(stamp)
    } if isinstance(alerts, dict) else {}


def global_block_until(state: Dict, now: float) -> Optional[float]:
    until = state.get("blocked_until")
    return until if is_finite_number(until) and until > now else None


def is_blocked(state: Dict, key: str, now: float) -> bool:
    if global_block_until(state, now) is not None:
        return True
    until = state.get("sources", {}).get(key, {}).get("blocked_until")
    return is_finite_number(until) and until > now


def active_blocks(state: Dict, now: float) -> ActiveBlocks:
    devices = {
        key: entry["blocked_until"] for key, entry in state.get("sources", {}).items()
        if key != UNKNOWN_SOURCE_KEY and is_finite_number(entry.get("blocked_until")) and entry["blocked_until"] > now
    }
    return ActiveBlocks(global_until=global_block_until(state, now), devices=devices)


def clear_all_blocks(state: Dict) -> None:
    """Lift every block and forget every count (the documented manual reset)."""
    state["blocked_until"] = None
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


def start_block(state: Dict, scope: str, now: float) -> BlockEvent:
    """Record a block on `scope` and decide whether it alerts."""
    blocked_until = now + BLOCK_SECONDS
    if scope == GLOBAL_BLOCK_SCOPE:
        state["blocked_until"] = blocked_until
        state["global_bad_attempts"] = []
        for entry in state["sources"].values():
            entry["bad_attempts"] = []
    else:
        entry = state["sources"][scope]
        entry["blocked_until"] = blocked_until
        entry["blocked_at"] = now
        entry["bad_attempts"] = []
    last_alerts = state.setdefault("last_alert_at", {})
    last_alert = last_alerts.get(scope)
    alert_due = not is_finite_number(last_alert) or now - last_alert >= BLOCK_ALERT_MIN_INTERVAL_SECONDS
    if alert_due:
        last_alerts[scope] = now
    return BlockEvent(scope=scope, blocked_until=blocked_until, alert_due=alert_due)


def record_bad_attempt(state: Dict, key: str, now: float) -> Optional[BlockEvent]:
    """Count one miss from `key` (caller checked it is not blocked). Returns the block it started, if any."""
    prune_sources(state, now)
    entry = state["sources"].setdefault(key, {"bad_attempts": [], "blocked_until": None, "blocked_at": None})
    entry["bad_attempts"].append(now)
    state["global_bad_attempts"] = recent_stamps(state.get("global_bad_attempts"), now) + [now]
    if len(entry["bad_attempts"]) >= BAD_TOKEN_LIMIT:
        if key == UNKNOWN_SOURCE_KEY:
            return start_block(state, GLOBAL_BLOCK_SCOPE, now)
        device_event = start_block(state, key, now)
        recently_blocked_devices = [
            other for other_key, other in state["sources"].items()
            if other_key != UNKNOWN_SOURCE_KEY and is_finite_number(other.get("blocked_at"))
            and now - other["blocked_at"] < BAD_TOKEN_WINDOW_SECONDS
        ]
        if len(recently_blocked_devices) >= GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES:
            return start_block(state, GLOBAL_BLOCK_SCOPE, now)
        return device_event
    if len(state["global_bad_attempts"]) >= GLOBAL_BAD_TOKEN_LIMIT:
        return start_block(state, GLOBAL_BLOCK_SCOPE, now)
    return None
