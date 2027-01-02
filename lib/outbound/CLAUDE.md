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
| `telegram_legacy.py` | Telegram-only functions older scripts still import. Delete once unused |

## Rules

- **Independent surfaces.** Each runs on its own thread; one that raises, exits or hangs never stops another. Adapters are imported lazily for the same reason.
- **Success is one delivery.** Callers retry on failure, so "one surface missed it" must not look like a failure.
- **Off means off.** An off surface is never a fallback. No usable config file means every surface is on, said loudly.
- **One ping.** Telegram buzzes by itself and goes first. The web chat event carries `meta.push`; the web app notifies only when it is true.
- **Nothing leaks.** Failure lines hold a class name or a known phrase, never message text, the token, or a path. `OutboundMessage` hides its text from `repr()`.
- **Time.** Once one surface delivered, a text send returns within 50 s (`RETURN_BY_SECONDS`): the health watchdog and the recovery doctor kill a sender at 60 s.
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

## Adding a surface

1. Write `<name>_surface.py` with a `Surface` subclass (four methods; raise `SurfaceFailed` / `SurfaceUnavailable` with printable text).
2. Add one line to `SURFACE_LOCATIONS` in `registry.py`. Put it before `webchat` if it buzzes the phone by itself (`pings_by_itself = True`).
3. Text waits of all surfaces must still add up to under 50 s (`test_outbound_dispatcher.py` checks).

## Testing

Fakes are in `tests/outbound_fakes.py` and `tests/outbound_request_capture.py`. By hand, set `MINERU_HOME` **and** `MINERU_INJECT_QUEUE_DIR` to scratch folders and `MINERU_KEYCHAIN_ACCOUNT` to a made-up name: an agent session inherits the live values of all three.
