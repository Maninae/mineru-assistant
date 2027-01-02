# lib/outbound: every message to the owner goes through here

`deliver(message)` sends one `OutboundMessage` to every surface that is on (Telegram, web chat) and returns one outcome per surface. Senders never name a surface; the owner picks surfaces with `bin/outbound`. Python 3.9, stdlib only.

```python
from lib.outbound import MediaKind, OutboundMessage, TextFormat, deliver

result = deliver(OutboundMessage.from_text("**Done** in 3 min", source="my-job"))
result = deliver(OutboundMessage.from_media(path, MediaKind.PHOTO, source="my-job", caption="Done"))
if not result.succeeded: ...   # nothing delivered; safe to retry
```

## Modules

| File | Responsibility |
|---|---|
| `message.py` / `result.py` | The message; the outcomes (`delivered`, `failed`, `off`, `unavailable`) |
| `surface.py` / `registry.py` | The adapter interface; which adapters exist and in what order |
| `dispatcher.py` | `deliver()`: threads, time limits, the one stderr line per failure |
| `routing.py` / `toggle_cli.py` | `config/outbound.json`: read, write; the `bin/outbound` command |
| `telegram_surface.py`, `telegram_api.py`, `telegram_credentials.py` | Telegram: formats and captions; HTTP; Keychain and allowlist |
| `webchat_surface.py`, `html_to_markdown.py`, `markdown_text.py` | Web chat: event log entry; conversion to Markdown |
| `session_inject.py`, `brief_push.py`, `imessage_copy.py` | Follow-ups `scripts/deliver-output.py` runs once after success |
| `copies.py` | The message its sender already put on one surface, copied to the others (`scripts/outbound_copy.py`) |
| `telegram_legacy.py` | Telegram-only functions older scripts still import. Delete once unused |

## Rules

- **Independent surfaces.** Each runs on its own thread; one that raises, exits or hangs never stops another. Adapters are imported lazily for the same reason.
- **Success is one delivery.** Callers retry on failure, so "one surface missed it" must not look like a failure.
- **Off means off.** An off surface is never a fallback. No usable config file means every surface is on, said loudly.
- **One ping.** Telegram buzzes by itself and goes first. The web chat event carries `meta.push`; the web app notifies only when it is true. An adapter sets `phone_buzzed` as soon as its first request was accepted, so a message that fails halfway still counts as the one ping.
- **Urgent senders check who rang.** A web chat delivery is a line in a file; its push needs the web app and the network. When Telegram failed and only the web chat has the message, `DeliveryResult.surfaces_to_retry_for_a_ping` names Telegram and `deliver-output.py` prints `Phone not pinged: telegram` (still exit 0). The recovery doctor then repeats the line with `--again-on telegram` (that surface only, no session copy); the health watchdog adds a macOS notification. Nothing of this happens when the owner turned Telegram off.
- **One recipient.** Telegram picks its recipient by Keychain account, the web chat by `MINERU_HOME`. The web chat refuses a workspace whose `keychain_account` (landline.json, default `mineru`) is not the sender's.
- **Only media is uploaded.** Telegram refuses a file that does not start like an image or a video, so a link to some other file never leaves the machine. Both surfaces follow a link to a real photo.
- **Nothing leaks.** Failure lines hold a class name or a known phrase, never message text, the token, or a path. `OutboundMessage` hides its text from `repr()`.
- **Time.** Once one surface delivered, a text send returns within 50 s (`RETURN_BY_SECONDS`): the health watchdog and the recovery doctor kill a sender at 60 s. Accepted cost: a Telegram rate-limit wait longer than that loses the Telegram copy of a text the web chat already has (the web chat then asks for the push).
- **Telegram's request bytes are pinned** by `tests/test_outbound_telegram_bytes.py`.

## The web chat event

`type` is `delivery` (text) or `media` (photo, video); `origin` is `delivery`; there is no `turn_id`; `body` is Markdown (absent for media without a caption). `meta` keys: `source` (string), `push` (bool, always present), `sensitive` (`true`, only when set), plus the media fields on a `media` event.

## Choosing a format

- `MARKDOWN` (default): what briefs and `--raw` use.
- `HTML`: Telegram's tag set. A sender that used `html.escape(text)` with `parse_mode="HTML"` keeps its exact bytes by passing that escaped text as `HTML`.
- `PLAIN`: shown as written. Use it for text another program produced.
- Captions default to `PLAIN`. A plain photo caption goes to Telegram escaped with `parse_mode=HTML`, a plain video caption with no parse mode, as the older senders did.
- `PHOTO_STYLE_BY_SOURCE` in `telegram_surface.py` keeps two older photo senders' requests byte-identical. Do not add new senders to it.
- A message holding a live link or code: `sensitive=True`, and no session inject (`scripts/secret_command/telegram_notice.py` is the example).

## Senders with their own request

Two keep one on purpose, and hand the other surfaces a copy through `scripts/outbound_copy.py --already-on telegram`: Landline's `deploy/watchdog.sh` (a bug here must not silence it; the command is `LANDLINE_ALERT_COPY_COMMAND` in the daemon-watchdog launchd template) and `mineru telegram photo` (refuses to send while Telegram is off: `outbound is-on`). Do not add a third.

## Adding a surface

1. Write `<name>_surface.py` with a `Surface` subclass (four methods; raise `SurfaceFailed` / `SurfaceUnavailable` with printable text).
2. Add one line to `SURFACE_LOCATIONS` in `registry.py`. Put it before `webchat` if it buzzes the phone by itself (set `self.phone_buzzed = True` once a request was accepted).
3. Text waits of all surfaces must still add up to under 50 s (`test_outbound_dispatcher.py` checks).

## Testing

Fakes are in `tests/outbound_fakes.py` and `tests/outbound_request_capture.py`. By hand, set `MINERU_HOME` **and** `MINERU_INJECT_QUEUE_DIR` to scratch folders and `MINERU_KEYCHAIN_ACCOUNT` to a made-up name (the same one as `keychain_account` in the scratch landline.json, or the web chat refuses): an agent session inherits the live values of all three.
