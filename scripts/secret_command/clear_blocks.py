"""Lift every /secret bad-token block by hand (and forget the bad-token counts).

    ~/.mineru/scripts/secret_command/clear-blocks.sh

Blocks expire on their own after 15 minutes; this is for lifting one early once you know the cause.
Prints what was lifted (scopes and times, never tokens) and logs one line to command.log.

Python 3.9-compatible. Stdlib only.
"""

import datetime
import sys
from pathlib import Path
from typing import List

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from lib.secret_tokens import SecretTokenStore, default_state_dir  # noqa: E402
from secret_command.telegram_notice import append_log, mineru_home  # noqa: E402


def main(argv: List[str]) -> int:
    token_store = SecretTokenStore(default_state_dir(mineru_home()))
    blocks = token_store.active_blocks()
    if token_store.clear_blocks():
        print("the token state file was unreadable and has been replaced; any open links were dropped")
    lifted = ["everyone"] if blocks.global_until is not None else []
    lifted += sorted(blocks.devices)
    for scope in lifted:
        until = blocks.global_until if scope == "everyone" else blocks.devices[scope]
        print("lifted block on %s (was until %s)" % (scope, datetime.datetime.fromtimestamp(until).strftime("%H:%M")))
    if not lifted:
        print("no active blocks; bad-token counts reset")
    append_log("clear-blocks", "", "lifted:%d" % len(lifted))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
