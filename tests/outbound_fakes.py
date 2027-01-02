"""Shared fakes for the `test_outbound_*` files: a fake Bot API, a web chat folder, scripted surfaces."""

import contextlib
import json
import os
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional
from unittest import mock

from lib import chat_event_log
from lib.outbound import registry
from lib.outbound.surface import Surface
from outbound_request_capture import FAKE_KEYCHAIN, FakeBotApi, fake_subprocess_run


@contextlib.contextmanager
def fake_outbound_environment(home: Path, statuses: Optional[List[Any]] = None,
                              keychain: Optional[Dict[str, str]] = None) -> Iterator[FakeBotApi]:
    """In-process sends under `home` with a fake Bot API and Keychain; yields the Bot API."""
    bot_api = FakeBotApi(statuses)
    run = fake_subprocess_run([], FAKE_KEYCHAIN if keychain is None else keychain)
    environment = {"MINERU_HOME": str(home), "MINERU_INJECT_QUEUE_DIR": str(home / "inject"),
                   "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
    with mock.patch.dict(os.environ, environment), mock.patch.object(urllib.request, "urlopen", bot_api), \
            mock.patch.object(subprocess, "run", run):
        yield bot_api


def enable_webchat(home: Path) -> Path:
    """Turn web chat on for the workspace at `home`; returns its private chat folder."""
    chat_dir = home / "chat"
    chat_dir.mkdir(mode=0o700)
    (home / "landline.json").write_text(json.dumps(
        {"transports": ["telegram", "webchat"], "webchat": {"state_dir": str(chat_dir)}}))
    return chat_dir


def chat_events(chat_dir: Path) -> List[Dict[str, Any]]:
    return list(chat_event_log.iter_log_events(chat_dir / chat_event_log.LOG_FILENAME))


class ScriptedSurface(Surface):
    """Runs `behavior(message, context)` as its send."""

    def __init__(self, behavior: Callable[..., None], pings: bool = False, first_wait: float = 5.0,
                 hard_limit: float = 5.0) -> None:
        self.behavior = behavior
        self.pings = pings
        self.first_wait, self.hard_limit = first_wait, hard_limit
        self.contexts: List[Any] = []

    def check_available(self, workspace: Path) -> None:
        return None

    def first_wait_seconds(self, message: Any) -> float:
        return self.first_wait

    def hard_limit_seconds(self, message: Any) -> float:
        return self.hard_limit

    def deliver(self, message: Any, context: Any) -> None:
        self.contexts.append(context)
        self.behavior(message, context)
        self.phone_buzzed = self.pings


@contextlib.contextmanager
def scripted_surfaces(**surfaces: ScriptedSurface) -> Iterator[None]:
    """Replace the registered adapters by name; every registered name must be given."""
    from lib.outbound import dispatcher, toggle_cli
    assert set(surfaces) == set(registry.surface_names())
    with mock.patch.object(dispatcher, "load_surface", surfaces.__getitem__), \
            mock.patch.object(toggle_cli, "load_surface", surfaces.__getitem__):
        yield
