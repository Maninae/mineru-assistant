#!/usr/bin/env python3
"""The /secret Keychain writer (app/secret_keychain_writer.py), against a fake `security` binary.

Covers: the value never appears in any process's argv (a `ps` snapshot while a slow fake `security -i`
holds the line), the stdin line's shape and quoting, input validation (empty, non-ASCII, newline, length),
and log silence on every failure path (non-zero exit, stderr noise that echoes the line, timeout, missing
binary). The real Keychain is never touched here; the end-to-end run covers it.

Run: /usr/bin/python3 -m pytest tests/test_secret_keychain_writer.py -q
"""

import logging
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401  (puts app/ on sys.path)

import secret_keychain_writer  # noqa: E402

DUMMY_VALUE = "ZZDUMMY-4417-value"


class FakeSecurityTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.capture_path = Path(self.tempdir.name) / "stdin.txt"
        self.original_bin = secret_keychain_writer.SECURITY_BIN
        self.original_timeout = secret_keychain_writer.SECURITY_TIMEOUT_SECONDS

    def tearDown(self) -> None:
        secret_keychain_writer.SECURITY_BIN = self.original_bin
        secret_keychain_writer.SECURITY_TIMEOUT_SECONDS = self.original_timeout
        self.tempdir.cleanup()

    def install_fake(self, body: str) -> None:
        fake_path = Path(self.tempdir.name) / "security"
        fake_path.write_text("#!/bin/bash\n" + body + "\n")
        fake_path.chmod(fake_path.stat().st_mode | stat.S_IXUSR)
        secret_keychain_writer.SECURITY_BIN = str(fake_path)

    def capture_logs(self):
        records = []

        class ListHandler(logging.Handler):
            def emit(self, record):
                records.append(self.format(record))

        handler = ListHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        previous_level = root_logger.level
        root_logger.setLevel(logging.DEBUG)
        self.addCleanup(root_logger.removeHandler, handler)
        self.addCleanup(root_logger.setLevel, previous_level)
        return records


class NoArgvTest(FakeSecurityTestBase):
    def test_value_absent_from_every_argv_while_security_runs(self):
        capture = shlex.quote(str(self.capture_path))
        self.install_fake("cat > %s; sleep 2; exit 0" % capture)
        result_holder = []
        writer_thread = threading.Thread(
            target=lambda: result_holder.append(
                secret_keychain_writer.write_secret_to_keychain("passport-number", DUMMY_VALUE, "in the drawer")))
        writer_thread.start()
        time.sleep(0.8)
        ps_snapshot = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,args="], capture_output=True, text=True).stdout
        writer_thread.join()
        self.assertEqual(result_holder, [True])
        self.assertIn(secret_keychain_writer.SECURITY_BIN + " -i", ps_snapshot, "fake security was not running during the snapshot")
        self.assertNotIn(DUMMY_VALUE, ps_snapshot)
        self.assertIn(DUMMY_VALUE, self.capture_path.read_text(), "value should arrive on stdin")


class CommandLineTest(unittest.TestCase):
    def test_line_shape(self):
        line = secret_keychain_writer.build_add_command_line("passport-number", DUMMY_VALUE, "in the drawer")
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(line.count("\n"), 1)
        self.assertTrue(line.startswith("add-generic-password -U -a mineru -s \"mineru-secret-passport-number\" -l \"Mineru secret: passport-number\" -j \"in the drawer\" -w "))

    def test_quoting_escapes_quotes_and_backslashes(self):
        quoted = secret_keychain_writer.quote_for_security_interactive('a"b\\c')
        self.assertEqual(quoted, '"a\\"b\\\\c"')

    def test_empty_note_clears_the_old_comment(self):
        # -U without -j would keep a replaced item's old note, which serve-secret.py texts alongside the value.
        line = secret_keychain_writer.build_add_command_line("passport-number", DUMMY_VALUE, "")
        self.assertIn(' -j "" ', line)


class ValidationTest(FakeSecurityTestBase):
    def test_rejects_bad_input_without_running_security(self):
        self.install_fake("touch %s; exit 0" % shlex.quote(str(self.capture_path)))
        cases = [
            ("passport-number", "", ""),
            ("passport-number", "line\nbreak", ""),
            ("passport-number", "tab\there", ""),
            ("passport-number", "ünïcode", ""),
            ("passport-number", "x" * 257, ""),
            ("passport-number", DUMMY_VALUE, "n" * 201),
            ("passport-number", DUMMY_VALUE, "note\nbreak"),
            ("passport-number", DUMMY_VALUE, "back\\slash"),
            ("Bad-Name", DUMMY_VALUE, ""),
            ("../escape", DUMMY_VALUE, ""),
            ("", DUMMY_VALUE, ""),
        ]
        for name, value, note in cases:
            self.assertFalse(secret_keychain_writer.write_secret_to_keychain(name, value, note), (name, value[:10], note[:10]))
        self.assertFalse(self.capture_path.exists())

    def test_accepts_max_lengths_and_punctuation(self):
        self.install_fake("cat > /dev/null; exit 0")
        self.assertTrue(secret_keychain_writer.write_secret_to_keychain("passport-number", "~" * 256, "n" * 200))
        self.assertTrue(secret_keychain_writer.write_secret_to_keychain("passport-number", "a \"q\" \\ $x `y` ;", ""))


class FailureLogSilenceTest(FakeSecurityTestBase):
    def assert_fails_silently(self) -> None:
        records = self.capture_logs()
        self.assertFalse(secret_keychain_writer.write_secret_to_keychain("passport-number", DUMMY_VALUE, "drawer"))
        self.assertTrue(records, "a failure should leave a (value-free) log line")
        for record in records:
            self.assertNotIn(DUMMY_VALUE, record)

    def test_nonzero_exit_that_echoes_the_line(self):
        self.install_fake("line=$(cat); echo \"bad: $line\"; echo \"bad: $line\" >&2; exit 1")
        self.assert_fails_silently()

    def test_zero_exit_with_stderr_complaint(self):
        self.install_fake("line=$(cat); echo \"add-generic-password: returned 2 $line\" >&2; exit 0")
        self.assert_fails_silently()

    def test_timeout(self):
        self.install_fake("cat > /dev/null; sleep 5")
        secret_keychain_writer.SECURITY_TIMEOUT_SECONDS = 0.5
        self.assert_fails_silently()

    def test_missing_binary(self):
        secret_keychain_writer.SECURITY_BIN = os.path.join(self.tempdir.name, "does-not-exist")
        self.assert_fails_silently()


if __name__ == "__main__":
    unittest.main()
