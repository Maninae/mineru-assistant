# secret_command: the script behind Telegram `/secret`

The operator stores a personal number (a passport or account number) from the phone without the value ever passing through Telegram, the AI session, argv, or a log. `/secret <name>` gets a one-time link; the link opens a form on the tailnet-only web app; Save writes the value into the macOS Keychain as `mineru-secret-<name>` (account `mineru`), the item `scripts/store-secret.sh` creates and `scripts/serve-secret.py` serves.

## Flow

```mermaid
sequenceDiagram
    participant Phone as Phone (Telegram + browser)
    participant Daemon as Landline daemon
    participant CLI as run.sh / cli.py
    participant App as Web app (/secret)
    participant KC as Keychain
    Phone->>Daemon: /secret passport-number
    Daemon->>CLI: spawn (lock-gated, arg as one argv element)
    CLI->>CLI: mint token (hash only on disk)
    CLI->>Phone: Telegram + web chat: <base>/secret#<token> (no preview)
    Phone->>App: GET /secret (fragment stays in the browser)
    Phone->>App: POST /api/secret/check {token} (never consumes)
    Phone->>App: POST /api/secret/store {token, value, note}
    App->>KC: security -i (value on stdin)
    App->>App: burn token
    App->>Phone: "Stored passport-number" page
    App-->>CLI: spawn secret_command.notify stored <name>
    CLI->>Phone: Telegram + web chat: Stored passport-number
```

- `/secret` alone replies with the stored names (`serve-secret.py --list`), no values.
- Landline runs custom commands only while the session is unlocked, detached, with the argument as ONE argv element, logging name and length only (claude-landline `CLAUDE.md`, "Custom commands").

## Files

| File | Role |
|---|---|
| `run.sh` | Landline entry point; runs `cli.py`, sends one fallback alert (without the argument) on any non-zero exit |
| `cli.py` | List names, validate the name, mint a token, send the link; exactly one message per run |
| `notify.py` | `stored <name>` / `blocked <everyone|device-ip> <until> <reason> [device-name]` lines, spawned detached by the web app (which never handles the bot token) |
| `base_url_config.py` | Reads and validates `webapp_base_url` from `$MINERU_HOME/config/secret-command.json` |
| `keychain_names.py` | Name-only Keychain lookups: the list (reusing serve-secret.py) and an attributes-only existence check |
| `telegram_notice.py` | Sends through `lib/outbound` (source `secret-command`, marked sensitive); the names-only log |
| `clear_blocks.py`, `clear-blocks.sh` | Lift every bad-token block by hand: `~/.mineru/scripts/secret_command/clear-blocks.sh` |
| `../../lib/secret_tokens.py`, `../../lib/secret_block_state.py` | Token store shared with the web app; the bad-token block rules |
| `../../app/secret_store_endpoint.py`, `../../app/secret_keychain_writer.py`, `../../app/secret_form.html`, `../../app/static/secret/` | Web side (see `app/CLAUDE.md`, contract #18) |

## Invariants

- The value exists only in the POST body and in memory on its way to `security -i`'s stdin. Never argv, a file, an env var, a log line, an exception message, a response body, or a URL.
- The token (256 bits) exists only in the message (the Telegram chat, and the web chat's private event log, which is also what the web app shows) and the browser. It is dead after one use or 10 minutes, so the copy left in the chat opens nothing. Keep it off one surface with `bin/outbound off webchat --source secret-command`. Notifications never show it: the message is marked sensitive. The state file (`cache/secret-command/pending-tokens.json`, dir 0700, file 0600) holds its SHA-256, the name, the expiry (10 min), and whether the name already had a value. The link puts it in the URL fragment, so no server log ever sees it, and the page wipes it from the address bar on load.
- GET never consumes a token; only a store whose Keychain write succeeded does. Re-minting a name cancels its previous link; at most 5 links are open.
- **Bad tokens block (the operator's decision, Dec 17 2026).** Rules live in `lib/secret_block_state.py`:
  - 10 bad tokens from one device in 15 minutes block that device for 15 minutes: both form endpoints refuse every token from it, valid ones included, with the ordinary 404.
  - Global block (everyone, and minting) for 15 minutes when the source is unknown, when 3 devices were blocked within 15 minutes, or after 30 bad tokens in 15 minutes from any mix of devices.
  - A blocked request is refused before any token lookup: nothing is consumed, counted, or extended. Counts start fresh when a block begins. Blocks live in the state file (survive a web app restart), expire on their own, and `clear-blocks.sh` lifts them by hand.
  - Device identity is the `X-Forwarded-For` that `tailscale serve` sets, folded to one device per node by `lib/tailnet_devices.py` (both of a node's tailnet addresses map to its IPv4 key, named by its MagicDNS label, never the self-reported host name; from `tailscale status --json`; without the CLI each address counts separately; a block is checked under the device key, every address the directory lists for the node, and the raw address, so a block that began during a lookup outage still covers the whole node once it recovers. Residual: if the web app restarts while the CLI is down, a node blocked under its IPv4 is not recognised from its IPv6 until the CLI is back): it overwrites any client copy (verified on 1.106.4 with forged headers, and end to end: forged `X-Forwarded-For` through serve blocked the real sender, not the forged address). The dispatcher accepts exactly one header holding a valid IP; anything else is "unknown", which counts toward the global block. A process on the Mac itself can reach the loopback port directly and forge it, which at worst causes the global block (or blocks the device it names); such a process could read the Keychain anyway.
  - Minting during a block: a global block makes `/secret <name>` answer "the form is blocked until HH:MM" with no link (and no token minted). A device block still mints, and the reply adds which device is blocked until when.
  - Alerts: every block that begins sends one Telegram line saying what is blocked (device name and address, or everyone), until when, why, and the clear command. A scope can only re-block after its 15 minutes, so that is at most four an hour per device.
  - The form sends nothing until the operator taps Continue (a trusted click, ignored for the first second after it appears; the page also sends `Cross-Origin-Opener-Policy: same-origin`), so a hostile web page that opens or re-points a `/secret#...` URL cannot spend the bad-token budget and block his device.
  - A state file that exists but cannot be read or parsed fails closed (transient errors such as running out of file descriptors are raised instead, a bland 500 that leaves links and blocks intact): its tokens are dropped, the file is replaced at once, and the form is blocked for everyone for 15 minutes with its own cause in the alert and the `/secret` reply ("could not be read"). A stored block never runs longer than 15 minutes from when it is read.
  - Tapping one of the operator's own dead links (used, expired, cancelled by a re-mint, or pushed out by the 5-link cap, in the last 25 minutes) is a plain 404 that does not count.
- Never `deliver-output.py --raw` for the link: `--raw` also injects the text into the AI session, and is not marked sensitive. The fallback alert in `run.sh` uses `--raw` because it carries no token and no argument.
- An invalid argument is never echoed (it may be a value typed in the name's place); names must contain a letter for the same reason.
- Values and notes are printable ASCII on one line: `security -w` prints anything else as hex, which serve-secret.py would text verbatim. Notes also refuse a backslash (`security` prints such a comment as hex and serve-secret.py drops it). The writer always passes `-j`, so replacing a value without a note clears the old note.
- The value field is `type=password` (a secure field, so the phone keyboard does not learn it); Show switches it to text. Save empties the field before sending (restored only if the save fails), so a password manager finds nothing to offer to save. Opening a second link in the same tab reloads the page for the new link.
- Python is `/usr/bin/python3` (3.9): no `X | None`, no `match`. `run.sh` `cd`s to the engine root (so the daemon's cwd cannot shadow a module) and sets `PYTHONPATH=<engine>:<engine>/scripts`; a crash logs its exception class (never the message) to `command.log`.
- With the web app's passphrase gate on, the link lands on the lock screen; `static/js/lock.js` keeps the token in memory, wipes it from the address bar, takes over a newer link opened while locked, and reloads the form after unlock.
- Landline acks every custom command ("▶️ /secret started…") before the script's own line, so the chat shows two messages per command; the script itself sends exactly one.

## Configuration and wiring (per install)

- `$MINERU_HOME/config/secret-command.json`: `{"webapp_base_url": "https://<mac>.<tailnet>.ts.net:<port>"}` (example: `engine/config/secret-command.example.json`). https only; plain http only to 127.0.0.1/localhost.
- `landline.json`: `"custom_commands": {"/secret": "<MINERU_HOME>/scripts/secret_command/run.sh"}`, then restart the daemon. The web app needs a restart to load the routes.

## Logs and testing

- `$MINERU_HOME/logs/secret-command/command.log`: time, action, name, outcome. The web app's own log has `secret stored: <name>` and request lines (paths only).
- Test seams: `SECRET_COMMAND_TELEGRAM_OUTBOX=<file>` (append messages instead of sending), `SECRET_COMMAND_DELIVER_BIN` (run.sh fallback sender).
- Tests: `/usr/bin/python3 -m pytest tests/test_secret_tokens.py tests/test_tailnet_devices.py tests/test_secret_keychain_writer.py tests/test_secret_store_endpoint.py tests/test_secret_command_cli.py -q` (no Keychain, no Telegram).
- End to end by hand: start a copy of the app on a spare port with a scratch `MINERU_HOME`, the outbox seam, and `PASSPHRASE_KEYCHAIN_SERVICE` pointed at a nonexistent item; mint for a throwaway name like `zz-test-<random>`; store a dummy value through the form; confirm `serve-secret.py --list` shows it; then `security delete-generic-password -a mineru -s mineru-secret-zz-test-<random>`.
