"""Harness: run a deliver-output.py in-process against a fake Bot API and record every request byte.

Used two ways, with the same scenarios:
  - the golden file `fixtures/outbound/telegram_requests.json` was recorded from the sender as it
    was BEFORE the outbound layer existed (`python3 tests/outbound_request_capture.py <script> <out>`);
  - `test_outbound_telegram_bytes.py` replays the scenarios on today's script and compares.

Nothing leaves the machine: `urllib.request.urlopen` and `subprocess.run` are both replaced, and
the fake `security` answers with made-up credentials. The random multipart boundary is normalized.
"""

import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLDEN_PATH = REPO_ROOT / "tests" / "fixtures" / "outbound" / "telegram_requests.json"
DELIVER_SCRIPT = REPO_ROOT / "scripts" / "deliver-output.py"

FAKE_KEYCHAIN = {
    "telegram-bot-token": "TESTTOKEN",
    "telegram-chat-id": "4242",
    "telegram-allowed-chat-ids": "1, 4242",
}
BOUNDARY_PATTERN = re.compile(rb"----[Mm]ineru(?:Boundary)?[0-9a-f]{32}")
NORMAL_BOUNDARY = b"----BOUNDARY"
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

LONG_BRIEF = "# Long brief\n\n" + "\n\n".join(
    "Paragraph %d has **bold**, `code <x>` & a [link](https://example.com/?a=1&b=2)." % n for n in range(90))

# name -> argv (TMP is replaced by the scenario's folder) and optional scripted statuses.
SCENARIOS: Dict[str, Dict[str, Any]] = {
    "raw_plain": {"argv": ["--raw", "hello there"]},
    "raw_joined_words": {"argv": ["--raw", "hello", "there"]},
    "raw_markup": {"argv": ["--raw", "**Job** `a<b>` failed & _why_ <tag> [log](https://example.com/x) \U0001f98a"]},
    "brief_file": {"argv": ["TMP/briefs_demo/demo-2026-01-02.md"]},
    "brief_long_chunked": {"argv": ["TMP/long.md"]},
    "plain_file": {"argv": ["--plain-file", "TMP/plain.txt"]},
    "photo_no_caption": {"argv": ["--photo", "TMP/shot.png"]},
    "photo_caption": {"argv": ["--photo", "TMP/shot.png", "--caption", "Smith & <Burns> **done**"]},
    "photo_long_caption": {"argv": ["--photo", "TMP/shot.png", "--caption", "x" * 1020 + "&&&&& tail & more"]},
    "photo_odd_name": {"argv": ["--photo", 'TMP/od"d  name.bin', "--caption", "c"]},
    "rate_limited_then_ok": {"argv": ["--raw", "retry me"], "statuses": [429, 200]},
    "bad_request": {"argv": ["--raw", "no"], "statuses": [400]},
    "network_down": {"argv": ["--raw", "no"], "statuses": ["network"]},
}


class FakeResponse(io.BytesIO):
    """What urlopen returns on success."""

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        return False


class FakeBotApi:
    """Replaces urlopen: records each request, answers from a script of statuses (then 200)."""

    def __init__(self, statuses: Optional[List[Any]] = None) -> None:
        self.statuses = list(statuses or [])
        self.requests: List[Dict[str, str]] = []

    def __call__(self, request: urllib.request.Request, timeout: Any = None) -> FakeResponse:
        headers = sorted((name.lower(), BOUNDARY_PATTERN.sub(NORMAL_BOUNDARY, value.encode()).decode())
                         for name, value in request.header_items())
        self.requests.append({
            "url": request.full_url,
            "method": request.get_method(),
            "headers": json.dumps(headers),
            "body": BOUNDARY_PATTERN.sub(NORMAL_BOUNDARY, request.data or b"").decode("latin-1"),
        })
        status = self.statuses.pop(0) if self.statuses else 200
        if status == "network":
            raise urllib.error.URLError("unreachable")
        if status != 200:
            body = json.dumps({"ok": False, "parameters": {"retry_after": 0}}).encode()
            raise urllib.error.HTTPError(request.full_url, status, "err", {}, io.BytesIO(body))
        return FakeResponse(b'{"ok": true, "result": {}}')


def fake_subprocess_run(calls: List[List[str]], keychain: Dict[str, str]) -> Callable[..., Any]:
    """A subprocess.run that answers `security` lookups and records (never runs) anything else."""
    def run(argv: List[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        if Path(argv[0]).name == "security":
            value = keychain.get(argv[argv.index("-s") + 1])
            return subprocess.CompletedProcess(argv, 0 if value else 44, stdout=(value or "") + "\n", stderr="")
        calls.append([str(part) for part in argv])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    return run


def load_script(script: Path) -> ModuleType:
    """Import a hyphenated script by path, fresh."""
    spec = importlib.util.spec_from_file_location("deliver_output_under_test", str(script))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_scenario_files(folder: Path) -> None:
    """The inputs the scenarios name."""
    (folder / "briefs_demo").mkdir()
    (folder / "briefs_demo" / "demo-2026-01-02.md").write_text(
        "# Demo Brief\n\nTLDR: All quiet.\n\n- one & two\n- ~~old~~ *new*\n\n```py\nif a < b:\n```\n", encoding="utf-8")
    (folder / "long.md").write_text(LONG_BRIEF, encoding="utf-8")
    (folder / "plain.txt").write_text("**bold** <b>x</b> & [a](b)\n", encoding="utf-8")
    (folder / "shot.png").write_bytes(PNG_BYTES)
    (folder / 'od"d  name.bin').write_bytes(PNG_BYTES)


def run_deliver_output(script: Path, argv: List[str], home: Path, statuses: Optional[List[Any]] = None,
                       keychain: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Run `script` with `argv` under the fakes. Returns requests, exit code, stdout, stderr, child argvs."""
    bot_api, child_calls = FakeBotApi(statuses), []  # type: ignore[var-annotated]
    stdout, stderr = io.StringIO(), io.StringIO()
    environment = {"MINERU_HOME": str(home), "MINERU_INJECT_QUEUE_DIR": str(home / "inject")}
    exit_code: Any = 0
    with mock.patch.dict(os.environ, environment), mock.patch.object(sys, "argv", ["deliver-output.py"] + argv), \
            mock.patch.object(urllib.request, "urlopen", bot_api), \
            mock.patch.object(subprocess, "run", fake_subprocess_run(
                child_calls, FAKE_KEYCHAIN if keychain is None else keychain)), \
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
            os.environ.pop(name, None)
        try:
            load_script(script).main()
        except SystemExit as exited:
            exit_code = exited.code
    return {"requests": bot_api.requests, "exit_code": exit_code, "stdout": stdout.getvalue(),
            "stderr": stderr.getvalue(), "children": child_calls}


def capture_all(script: Path) -> Dict[str, Any]:
    """Every scenario on a Telegram-only install: requests, exit code and stdout (paths as TMP)."""
    captured = {}
    for name, scenario in SCENARIOS.items():
        with tempfile.TemporaryDirectory() as raw_folder:
            folder = Path(raw_folder)
            write_scenario_files(folder)
            argv = [token.replace("TMP", raw_folder) for token in scenario["argv"]]
            run = run_deliver_output(script, argv, folder, scenario.get("statuses"))
            captured[name] = {"requests": run["requests"], "exit_code": run["exit_code"],
                              "stdout": run["stdout"].replace(raw_folder, "TMP")}
    return captured


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(json.dumps(capture_all(Path(sys.argv[1]).resolve()), indent=1, sort_keys=True) + "\n")
