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
    CLI->>Phone: Telegram: <base>/secret#<token> (no preview)
    Phone->>App: GET /secret (fragment stays in the browser)
    Phone->>App: POST /api/secret/check {token} (never consumes)
    Phone->>App: POST /api/secret/store {token, value, note}
    App->>KC: security -i (value on stdin)
    App->>App: burn token
    App->>Phone: "Stored passport-number" page
    App-->>CLI: spawn secret_command.notify stored <name>
    CLI->>Phone: Telegram: Stored passport-number
```

- `/secret` alone replies with the stored names (`serve-secret.py --list`), no values.
- Landline runs custom commands only while the session is unlocked, detached, with the argument as ONE argv element, logging name and length only (claude-landline `CLAUDE.md`, "Custom commands").

## Files

| File | Role |
|---|---|
| `run.sh` | Landline entry point; runs `cli.py`, sends one fallback alert (without the argument) on any non-zero exit |
| `cli.py` | List names, validate the name, mint a token, send the link; exactly one Telegram line per run |
| `notify.py` | `stored <name>` / `lockout` lines, spawned detached by the web app (which never handles the bot token) |
| `base_url_config.py` | Reads and validates `webapp_base_url` from `$MINERU_HOME/config/secret-command.json` |
| `keychain_names.py` | Name-only Keychain lookups: the list (reusing serve-secret.py) and an attributes-only existence check |
| `telegram_notice.py` | Sends through `scripts/deliver-output.py` in-process; the names-only log |
| `../../lib/secret_tokens.py` | Token store shared with the web app |
| `../../app/secret_store_endpoint.py`, `../../app/secret_keychain_writer.py`, `../../app/secret_form.html`, `../../app/static/secret/` | Web side (see `app/CLAUDE.md`, contract #18) |

## Invariants

- The value exists only in the POST body and in memory on its way to `security -i`'s stdin. Never argv, a file, an env var, a log line, an exception message, a response body, or a URL.
- The token (256 bits) exists only in the Telegram message and the browser. The state file (`cache/secret-command/pending-tokens.json`, dir 0700, file 0600) holds its SHA-256, the name, the expiry (10 min), and whether the name already had a value. The link puts it in the URL fragment, so no server log ever sees it, and the page wipes it from the address bar on load.
- GET never consumes a token; only a store whose Keychain write succeeded does. Re-minting a name cancels its previous link; at most 5 links are open.
- Bad tokens: counted, and 10 in 15 minutes raises a Telegram alarm (at most hourly). They never block a valid link or minting: a 256-bit token cannot be guessed, so a block protects nothing, and both audit rounds showed that any device able to reach the web app (it can forge `Origin`) could use a block to keep `/secret` dead. Tapping one of the operator's own dead links (used, expired, cancelled by a re-mint, or pushed out by the 5-link cap, in the last 10 minutes) is a plain 404 that does not count. The warning log line is as rate-limited as the alert.
- Never `deliver-output.py --raw` for the link: `--raw` also injects the text into the AI session. The fallback alert in `run.sh` uses `--raw` because it carries no token and no argument.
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
- Tests: `/usr/bin/python3 -m pytest tests/test_secret_tokens.py tests/test_secret_keychain_writer.py tests/test_secret_store_endpoint.py tests/test_secret_command_cli.py -q` (no Keychain, no Telegram).
- End to end by hand: start a copy of the app on a spare port with a scratch `MINERU_HOME`, the outbox seam, and `PASSPHRASE_KEYCHAIN_SERVICE` pointed at a nonexistent item; mint for a throwaway name like `zz-test-<random>`; store a dummy value through the form; confirm `serve-secret.py --list` shows it; then `security delete-generic-password -a mineru -s mineru-secret-zz-test-<random>`.
