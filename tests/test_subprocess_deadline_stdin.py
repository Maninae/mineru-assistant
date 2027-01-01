"""`run_with_deadline(stdin_text=...)` under the Python launchd uses (3.9 raised on the closed pipe)."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
SYSTEM_PYTHON = "/usr/bin/python3"
PROBE = ("from health_watchdog.subprocess_deadline import run_with_deadline as run\n"
         "text = 'x' * 1000000\n"
         "assert run(['/bin/cat'], 20, stdin_text=text).stdout == text\n"
         "assert run(['/bin/sleep', '30'], 0.5, stdin_text=text).status == 'timeout'\n")


@pytest.mark.skipif(not os.path.exists(SYSTEM_PYTHON), reason="no system python")
def test_stdin_text_reaches_the_child_on_the_system_python():
    done = subprocess.run([SYSTEM_PYTHON, "-c", PROBE], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, PYTHONPATH=str(SCRIPTS_DIR)))
    assert done.returncode == 0, done.stderr
