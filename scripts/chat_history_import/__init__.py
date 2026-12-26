"""Import old Telegram transcripts (`memory/daily/YYYY-MM-DD_telegram.md`) into the web chat's history store.

Run (dry run first; it writes nothing):

    PYTHONPATH=<engine>/scripts:<engine> /usr/bin/python3 -m chat_history_import \\
        --chat-dir <absolute chat dir> \\
        --transcripts <workspace>/memory/daily \\
        --dry-run

then the same without `--dry-run`. Run it from the engine checkout (`cd <engine>`), or from any
folder without its own `lib/`: `python -m` puts the current folder first on `sys.path`, so from
the workspace root Python would import the workspace's `lib/` instead of the engine's.
`<engine>` is the engine checkout (the folder holding `lib/`, `app/` and `scripts/`); the chat dir is the web chat's `MINERU_CHAT_DIR` (Landline's
`webchat.state_dir`). Undo with `--remove` (moves the store aside, never deletes) or
`trash <chat dir>/history/imported.jsonl`.

Modules:
  - `__main__.py`: arguments, defaults from `<workspace>/landline.json`, the import/merge/write flow.
  - `transcript_parser.py`: one transcript file -> entries (`**Name** (HH:MM): ` headers, media
    prefixes, assistant excerpts, ts and hid).
  - `event_dedupe.py`: skips entries the web chat already shows (`events.jsonl` + `archive/`).

Output is counts only, never message text. Exit 0 success, 2 bad arguments, 1 failure.
Python 3.9, stdlib only.
"""
