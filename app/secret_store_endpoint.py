"""HTTP layer for the `/secret` store flow: the form page, a non-consuming token check, the one-shot store.

Routes (wired in server.py):
    GET  /secret              the form (static HTML; the token rides in the URL fragment, which the
                              browser never sends, so neither this server nor its access log sees it)
    POST /api/secret/check    {"token"} -> 200 {"name", "replaces_existing", "expires_in_seconds"} | 404
    POST /api/secret/store    {"token", "value", "note"} -> 200 {"stored": name} | 400 | 404 | 500

- The token (minted by scripts/secret_command/, state in lib/secret_tokens.py) is the only capability; the
  routes work the same with the passphrase gate off, and stay behind it when it is on.
- Every failed token (unknown, malformed, expired, used) gets the dispatcher's own unknown-route
  404 (same body and headers).
- `check` never consumes; only a store whose Keychain write succeeded burns the token.
- Both POSTs require a present, allowlisted Origin (`requires_origin`, enforced by server.py's write guard)
  on top of its JSON content-type check, and cap the body at SECRET_MAX_BODY_BYTES.
- The value lives only in the request body and on its way to app/secret_keychain_writer.py. It is never
  logged, echoed in a response, or attached to an exception: every handler catches everything and logs
  the exception class name only.
- Bad tokens block the sending device (its tailnet IP from serve's `X-Forwarded-For`, via the dispatcher)
  or, as the backstop, everyone, for 15 minutes (rules: lib/secret_block_state.py). A blocked request gets
  the same 404 and never reaches a token lookup.
- On a stored value (and when any block begins) a detached `secret_command.notify` process sends one
  Telegram line naming the secret; this process never handles the bot token.

Python 3.9-compatible. Stdlib only.
"""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import MINERU_HOME
from http_helpers import BASE_SECURITY_HEADERS, error_response
import secret_keychain_writer

# `lib/` sits beside `app/` in the engine clone (same anchoring as feeds.py and unlock_gate.py).
ENGINE_ROOT = Path(__file__).resolve().parent.parent
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))
from lib.secret_tokens import BLOCK_SECONDS, SecretTokenStore, default_state_dir  # noqa: E402
from lib.tailnet_devices import DeviceIdentity, TailnetDeviceDirectory  # noqa: E402

logger = logging.getLogger(__name__)

SECRET_MAX_BODY_BYTES = 2048
# Outside static/, so the form exists at exactly one URL (with this module's strict headers).
SECRET_FORM_PAGE = Path(__file__).resolve().parent / "secret_form.html"
PYTHON_FOR_NOTIFIER = "/usr/bin/python3"
# Shared with the minting CLI; tests swap this for a tempdir-backed store.
TOKEN_STORE = SecretTokenStore(default_state_dir(MINERU_HOME))
# Folds a device's IPv4 and IPv6 tailnet addresses into one block key and names it for alerts.
DEVICE_DIRECTORY = TailnetDeviceDirectory()


def resolve_device(client_address: Optional[str]) -> DeviceIdentity:
    """The requesting device (key None when the dispatcher could not trust the source)."""
    return DEVICE_DIRECTORY.resolve(client_address)


def device_aliases(device: DeviceIdentity, client_address: Optional[str]) -> Tuple[str, ...]:
    """Every address a block on this device may sit under: the node's addresses plus the raw one."""
    return tuple(device.addresses) + ((client_address,) if client_address else ())

# Stricter than the app's DEFAULT_CSP: no inline style, no data: images, no frames, nothing third-party.
SECRET_PAGE_CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "connect-src 'self'; "
    "img-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

INVALID_VALUE_MESSAGE = "The value must be 1-256 characters of plain keyboard text (letters, digits, punctuation, spaces) on one line."
INVALID_NOTE_MESSAGE = "The note must be at most 200 characters of plain keyboard text on one line, without a backslash."


def secret_route_headers(content_type: str, body_length: int) -> Dict[str, str]:
    """Base security headers with the stricter CSP and no caching anywhere."""
    headers = dict(BASE_SECURITY_HEADERS)
    headers["Content-Security-Policy"] = SECRET_PAGE_CSP
    headers["Cache-Control"] = "no-store"
    # A page that opened this one loses its handle to it, so it cannot keep re-pointing the window.
    headers["Cross-Origin-Opener-Policy"] = "same-origin"
    headers["Pragma"] = "no-cache"
    headers["Content-Type"] = content_type
    headers["Content-Length"] = str(body_length)
    return headers


def secret_json_response(payload: Dict, status: int) -> Tuple[int, Dict[str, str], bytes]:
    body = json.dumps(payload).encode("utf-8")
    return status, secret_route_headers("application/json; charset=utf-8", len(body)), body


def not_found_response() -> Tuple[int, Dict[str, str], bytes]:
    """The dispatcher's own unknown-route 404 (same body and headers), so a dead token looks like no route."""
    return error_response(404, "not found")


def parse_json_object(raw_body: bytes) -> Dict:
    """The body as a dict, or {} for anything else (bad UTF-8, bad JSON, a non-object)."""
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def strip_one_trailing_newline(text: object) -> object:
    """The only normalisation applied to user input: one trailing newline (a paste artefact)."""
    if isinstance(text, str):
        if text.endswith("\r\n"):
            return text[:-2]
        if text.endswith("\n"):
            return text[:-1]
    return text


def notifier_command(arguments: List[str]) -> List[str]:
    return [PYTHON_FOR_NOTIFIER, "-m", "secret_command.notify"] + arguments


def spawn_notifier(arguments: List[str]) -> None:
    """Fire-and-forget the Telegram notice (argv carries a secret NAME at most, never a value)."""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join([str(ENGINE_ROOT), str(ENGINE_ROOT / "scripts")])
    try:
        subprocess.Popen(
            notifier_command(arguments),
            cwd=str(ENGINE_ROOT),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError, TypeError) as spawn_error:
        logger.warning("secret notifier failed to start (%s)", type(spawn_error).__name__)


def report_block(token_result, device: DeviceIdentity) -> None:
    """Log and alert (Telegram) every block that begins: scope, end time, cause, and the device's name."""
    event = token_result.block_started
    if event is None:
        return
    logger.warning("secret store: blocked %s for %d s (%s)", event.scope, BLOCK_SECONDS, event.reason)
    if event.alert_due:
        arguments = ["blocked", event.scope, str(int(event.blocked_until)), event.reason]
        if device.label and event.scope == device.key:
            arguments.append(device.label)
        spawn_notifier(arguments)


# --- Handlers ---------------------------------------------------------------------------------------

def handle_secret_form_page(_match, _query) -> Tuple[int, Dict[str, str], bytes]:
    """GET /secret: the static form. Holds no name, no token, no value."""
    try:
        body = SECRET_FORM_PAGE.read_bytes()
    except OSError:
        return not_found_response()
    return 200, secret_route_headers("text/html; charset=utf-8", len(body)), body


def handle_secret_check_post(_match, _query, raw_body: bytes, host: Optional[str] = None,
                             client_source: Optional[str] = None) -> Tuple[int, Dict[str, str], bytes]:
    """POST /api/secret/check: what the token grants, without consuming it."""
    try:
        token = parse_json_object(raw_body).get("token")
        device = resolve_device(client_source)
        token_check = TOKEN_STORE.check(token, source=device.key, aliases=device_aliases(device, client_source))
        report_block(token_check, device)
        if token_check.pending is None:
            return not_found_response()
        pending = token_check.pending
        expires_in_seconds = max(0, int(pending.expires_at - TOKEN_STORE.clock()))
        return secret_json_response({
            "name": pending.name,
            "replaces_existing": pending.replaces_existing,
            "expires_in_seconds": expires_in_seconds,
        }, 200)
    except Exception as unexpected_error:  # noqa: BLE001 - never let a traceback reach the log
        logger.warning("secret check failed (%s)", type(unexpected_error).__name__)
        return secret_json_response({"error": "internal error"}, 500)


def handle_secret_store_post(_match, _query, raw_body: bytes, host: Optional[str] = None,
                             client_source: Optional[str] = None) -> Tuple[int, Dict[str, str], bytes]:
    """POST /api/secret/store: validate, write to the Keychain, burn the token, notify."""
    try:
        request_fields = parse_json_object(raw_body)
        token = request_fields.get("token")
        device = resolve_device(client_source)
        token_check = TOKEN_STORE.check(token, source=device.key, aliases=device_aliases(device, client_source))
        report_block(token_check, device)
        if token_check.pending is None:
            return not_found_response()

        value = strip_one_trailing_newline(request_fields.get("value"))
        note = strip_one_trailing_newline(request_fields.get("note", ""))
        if note is None:
            note = ""
        if not secret_keychain_writer.is_storable_text(value, secret_keychain_writer.MAX_SECRET_VALUE_CHARS, allow_empty=False):
            return secret_json_response({"error": INVALID_VALUE_MESSAGE}, 400)
        if not isinstance(note, str) or not secret_keychain_writer.is_storable_note(note):
            return secret_json_response({"error": INVALID_NOTE_MESSAGE}, 400)

        redeem_result = TOKEN_STORE.redeem(
            token,
            lambda pending: secret_keychain_writer.write_secret_to_keychain(pending.name, value, note),
            source=device.key,
            aliases=device_aliases(device, client_source),
        )
        report_block(redeem_result, device)
        if not redeem_result.token_valid:
            return not_found_response()
        if redeem_result.pending is None:
            return secret_json_response({"error": "Could not save to the Keychain. The link still works; try again."}, 500)
        stored_name = redeem_result.pending.name
        logger.info("secret stored: %s", stored_name)
        spawn_notifier(["stored", stored_name])
        return secret_json_response({"stored": stored_name}, 200)
    except Exception as unexpected_error:  # noqa: BLE001 - never let a traceback (and the value) reach the log
        logger.warning("secret store failed (%s)", type(unexpected_error).__name__)
        return secret_json_response({"error": "internal error"}, 500)


for secret_post_handler in (handle_secret_check_post, handle_secret_store_post):
    secret_post_handler.max_body_bytes = SECRET_MAX_BODY_BYTES
    secret_post_handler.requires_origin = True
    secret_post_handler.wants_client_source = True
