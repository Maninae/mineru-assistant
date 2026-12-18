#!/usr/bin/env python3
"""The Telegram `/secret` command (scripts/secret_command/): CLI, notifier, base-URL config, run.sh fallback.

Telegram goes to a file through the SECRET_COMMAND_TELEGRAM_OUTBOX seam; Keychain name lookups are
stubbed; MINERU_HOME is a tempdir. Nothing is sent and the Keychain is never touched.

Covers: list (empty / names), mint (link shape, token only as a hash on disk, replace notice, re-mint),
usage for bad or value-like names without echoing them, missing/bad config, lockout refusal, lookup
failure, the log carrying names only, the notifier's argv rules, base-URL validation, and run.sh's
fallback alert when the CLI cannot reply.

Run: /usr/bin/python3 -m pytest tests/test_secret_command_cli.py -q
"""

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE_ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ENGINE_ROOT), str(ENGINE_ROOT / "scripts")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from lib.secret_tokens import BAD_TOKEN_LIMIT, SecretTokenStore, default_state_dir, hash_token  # noqa: E402
from secret_command import clear_blocks, cli, notify  # noqa: E402
from secret_command.base_url_config import BaseUrlConfigError, validate_base_url  # noqa: E402

RUN_SH = ENGINE_ROOT / "scripts" / "secret_command" / "run.sh"
LINK_PATTERN = re.compile(r"(https?://[^\s#]+)/secret#([A-Za-z0-9_-]{43})")


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.home = Path(self.tempdir.name) / "home"
        (self.home / "config").mkdir(parents=True)
        self.write_config({"webapp_base_url": "https://box.example-tailnet.ts.net:8443"})
        self.outbox = Path(self.tempdir.name) / "outbox.txt"
        environment = {"MINERU_HOME": str(self.home), "SECRET_COMMAND_TELEGRAM_OUTBOX": str(self.outbox),
                       "MINERU_TAILSCALE_BIN": str(Path(self.tempdir.name) / "no-tailscale")}
        env_patch = mock.patch.dict(os.environ, environment)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.existing_names = []
        for target, replacement in (
            ("list_secret_names", lambda: list(self.existing_names)),
            ("secret_exists", lambda name: name in self.existing_names),
        ):
            patcher = mock.patch.object(cli.keychain_names, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tempdir.cleanup()

    def write_config(self, payload):
        (self.home / "config" / "secret-command.json").write_text(json.dumps(payload))

    def messages(self):
        if not self.outbox.exists():
            return []
        return [chunk.strip("\n") for chunk in self.outbox.read_text().split("\n---\n") if chunk.strip()]

    def log_text(self):
        log_path = self.home / "logs" / "secret-command" / "command.log"
        return log_path.read_text() if log_path.exists() else ""


class ListTest(CliTestBase):
    def test_empty_list(self):
        self.assertEqual(cli.main([]), 0)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("No secrets stored yet", self.messages()[0])

    def test_whitespace_argument_lists(self):
        self.existing_names = ["passport-number", "library-card"]
        self.assertEqual(cli.main(["   "]), 0)
        self.assertIn("passport-number, library-card", self.messages()[0])

    def test_list_failure_still_replies(self):
        with mock.patch.object(cli.keychain_names, "list_secret_names", side_effect=OSError("x")):
            self.assertEqual(cli.main([]), 0)
        self.assertIn("could not list", self.messages()[0])


class MintTest(CliTestBase):
    def test_mint_sends_one_link_and_stores_only_a_hash(self):
        self.assertEqual(cli.main(["passport-number"]), 0)
        messages = self.messages()
        self.assertEqual(len(messages), 1)
        match = LINK_PATTERN.search(messages[0])
        self.assertIsNotNone(match, messages[0])
        self.assertEqual(match.group(1), "https://box.example-tailnet.ts.net:8443")
        token = match.group(2)
        self.assertNotIn("replaces", messages[0])
        state_dir = default_state_dir(self.home)
        self.assertEqual(stat.S_IMODE(os.stat(state_dir).st_mode), 0o700)
        state_text = (state_dir / "pending-tokens.json").read_text()
        self.assertNotIn(token, state_text)
        self.assertIn(hash_token(token), state_text)
        self.assertEqual(SecretTokenStore(state_dir).check(token).pending.name, "passport-number")
        self.assertNotIn(token, self.log_text())
        self.assertIn("mint\tpassport-number\tlink-sent", self.log_text())

    def test_replace_notice_when_name_exists(self):
        self.existing_names = ["passport-number"]
        cli.main(["passport-number"])
        self.assertIn("replaces the value already stored", self.messages()[0])
        token = LINK_PATTERN.search(self.messages()[0]).group(2)
        self.assertTrue(SecretTokenStore(default_state_dir(self.home)).check(token).pending.replaces_existing)

    def test_remint_invalidates_previous_link(self):
        cli.main(["passport-number"])
        cli.main(["passport-number"])
        first_token, second_token = [LINK_PATTERN.search(message).group(2) for message in self.messages()]
        store = SecretTokenStore(default_state_dir(self.home))
        self.assertIsNone(store.check(first_token).pending)
        self.assertIsNotNone(store.check(second_token).pending)

    def test_bad_names_get_usage_without_echo(self):
        for argument in ("Passport", "123-45-6789", "9876543210", "two words", "../etc", "-x", "a" * 65, "name_with_underscore"):
            self.outbox.write_text("") if self.outbox.exists() else None
            self.assertEqual(cli.main([argument]), 0)
            message = self.messages()[0]
            self.assertIn("/secret &lt;name&gt;", message)
            self.assertNotIn(argument, message)
            self.assertNotIn(argument, self.log_text())
        self.assertFalse((default_state_dir(self.home) / "pending-tokens.json").exists())

    def test_two_argv_elements_get_usage(self):
        self.assertEqual(cli.main(["passport-number", "extra"]), 0)
        self.assertIn("/secret &lt;name&gt;", self.messages()[0])

    def test_missing_config_replies_with_reason(self):
        (self.home / "config" / "secret-command.json").unlink()
        self.assertEqual(cli.main(["passport-number"]), 0)
        self.assertIn("could not create a link", self.messages()[0])
        self.assertIn("webapp_base_url", self.messages()[0])
        self.assertIsNone(LINK_PATTERN.search(self.messages()[0]))

    def test_insecure_config_refused(self):
        self.write_config({"webapp_base_url": "http://box.example-tailnet.ts.net"})
        cli.main(["passport-number"])
        self.assertIn("must use https", self.messages()[0])

    def test_global_block_answers_without_a_link(self):
        store = SecretTokenStore(default_state_dir(self.home))
        for _ in range(BAD_TOKEN_LIMIT):
            store.check("q" * 43)
        self.assertEqual(cli.main(["passport-number"]), 0)
        message = self.messages()[0]
        self.assertIsNone(LINK_PATTERN.search(message))
        self.assertRegex(message, r"form is blocked until \d{1,2}:\d{2}")
        self.assertNotIn('"passport-number"', (default_state_dir(self.home) / "pending-tokens.json").read_text())

    def test_unreadable_state_reply_names_the_real_cause(self):
        SecretTokenStore(default_state_dir(self.home)).mint("other-name", False)
        (default_state_dir(self.home) / "pending-tokens.json").write_text("{corrupt")
        cli.main(["passport-number"])
        message = self.messages()[0]
        self.assertIsNone(LINK_PATTERN.search(message))
        self.assertIn("could not be read", message)
        self.assertNotIn("bad link attempts", message)

    def test_device_block_still_mints_and_says_which_device(self):
        store = SecretTokenStore(default_state_dir(self.home))
        for _ in range(BAD_TOKEN_LIMIT):
            store.check("q" * 43, source="100.64.0.11")
        cli.main(["passport-number"])
        message = self.messages()[0]
        self.assertIsNotNone(LINK_PATTERN.search(message))
        self.assertIn("100.64.0.11", message)
        self.assertRegex(message, r"blocked from the form until \d{1,2}:\d{2}")

    def test_clear_blocks_command(self):
        store = SecretTokenStore(default_state_dir(self.home))
        for _ in range(BAD_TOKEN_LIMIT):
            store.check("q" * 43)
        self.assertEqual(clear_blocks.main([]), 0)
        self.assertIsNone(store.active_blocks().global_until)
        self.assertIn("clear-blocks", self.log_text())

    def test_broken_token_dir_is_not_reported_as_lockout(self):
        state_dir = default_state_dir(self.home)
        state_dir.parent.mkdir(parents=True)
        real_dir = Path(self.tempdir.name) / "elsewhere"
        real_dir.mkdir()
        state_dir.symlink_to(real_dir)
        cli.main(["passport-number"])
        self.assertIn("token store error: PermissionError", self.messages()[0])
        self.assertNotIn("bad link attempts", self.messages()[0])

    def test_link_is_an_explicit_anchor(self):
        cli.main(["passport-number"])
        message = self.messages()[0]
        token = LINK_PATTERN.search(message).group(2)
        self.assertIn('<a href="https://box.example-tailnet.ts.net:8443/secret#%s">' % token, message)

    def test_outbox_seam_file_is_private(self):
        cli.main(["passport-number"])
        self.assertEqual(stat.S_IMODE(os.stat(self.outbox).st_mode), 0o600)

    def test_keychain_lookup_failure_replies(self):
        with mock.patch.object(cli.keychain_names, "secret_exists", side_effect=subprocess.TimeoutExpired("security", 15)):
            self.assertEqual(cli.main(["passport-number"]), 0)
        self.assertIn("Keychain lookup failed", self.messages()[0])

    def test_send_failure_exits_1(self):
        with mock.patch.object(cli, "send_telegram_html", lambda text: False):
            self.assertEqual(cli.main(["passport-number"]), 1)
        self.assertIn("send-failed", self.log_text())


class NotifyTest(CliTestBase):
    def test_stored_and_blocked(self):
        until = 1_900_000_000
        self.assertEqual(notify.main(["stored", "passport-number"]), 0)
        self.assertEqual(notify.main(["blocked", "everyone", str(until), "many-misses"]), 0)
        self.assertEqual(notify.main(["blocked", "100.64.0.11", str(until), "device", "phone <b>"]), 0)
        stored_message, global_message, device_message = self.messages()
        self.assertIn("30 bad link attempts", global_message)
        self.assertIn("phone &lt;b&gt; (100.64.0.11)", device_message)
        self.assertEqual(notify.main(["blocked", "everyone", str(until), "state-unreadable"]), 0)
        self.assertIn("could not be read", self.messages()[-1])
        self.assertIn("Stored <b>passport-number</b>", stored_message)
        hh_mm = __import__("datetime").datetime.fromtimestamp(until).strftime("%H:%M")
        self.assertIn("/secret is blocked until " + hh_mm, global_message)
        self.assertIn("100.64.0.11", device_message)
        self.assertIn("blocked until " + hh_mm, device_message)

    def test_rejects_anything_else(self):
        for argv in ([], ["stored"], ["stored", "Bad Name"], ["stored", "a", "b"], ["lockout"], ["blocked", "evil<b>", "1900000000"],
                     ["blocked", "everyone", "soon", "device"], ["blocked", "everyone", "nan", "device"], ["blocked", "everyone"],
                     ["blocked", "everyone", "1900000000", "made-up-reason"], ["other"]):
            self.assertEqual(notify.main(argv), 2)
        self.assertEqual(self.messages(), [])


class BaseUrlTest(unittest.TestCase):
    def test_accepts(self):
        self.assertEqual(validate_base_url("https://box.example.ts.net:8443"), "https://box.example.ts.net:8443")
        self.assertEqual(validate_base_url(" https://box.example.ts.net/ "), "https://box.example.ts.net")
        self.assertEqual(validate_base_url("http://127.0.0.1:5299"), "http://127.0.0.1:5299")

    def test_rejects(self):
        for bad in ("", None, 5, "ftp://x", "http://box.example.ts.net", "https://user:pw@box.example",
                    "https://box.example/path", "https://box.example?q=1", "https://box.example#frag",
                    "https://", "https://box.example:notaport", "javascript:alert(1)"):
            with self.assertRaises(BaseUrlConfigError, msg=repr(bad)):
                validate_base_url(bad)


class RunShTest(unittest.TestCase):
    def test_cwd_modules_cannot_shadow_imports(self):
        with tempfile.TemporaryDirectory() as tempdir:
            temp = Path(tempdir)
            hostile_cwd = temp / "cwd"
            hostile_cwd.mkdir()
            for module_name in ("html", "secrets", "json"):
                (hostile_cwd / (module_name + ".py")).write_text("raise SystemExit('shadowed %s')\n" % module_name)
            (hostile_cwd / "lib").mkdir()
            (hostile_cwd / "lib" / "__init__.py").write_text("raise SystemExit('shadowed lib')\n")
            environment = dict(os.environ)
            environment.update({"MINERU_HOME": str(temp / "home"), "SECRET_COMMAND_TELEGRAM_OUTBOX": str(temp / "outbox.txt")})
            result = subprocess.run([str(RUN_SH)], cwd=str(hostile_cwd), env=environment, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("shadowed", result.stderr)

    def test_crash_class_lands_in_command_log(self):
        with tempfile.TemporaryDirectory() as tempdir:
            temp = Path(tempdir)
            fake_deliver = temp / "fake_deliver.py"
            fake_deliver.write_text("pass\n")
            environment = dict(os.environ)
            environment.update({
                "MINERU_HOME": str(temp / "home"),
                "SECRET_COMMAND_TELEGRAM_OUTBOX": str(temp),
                "SECRET_COMMAND_DELIVER_BIN": str(fake_deliver),
            })
            subprocess.run([str(RUN_SH), "123-45-6789"], env=environment, capture_output=True, text=True, timeout=60)
            log_text = (temp / "home" / "logs" / "secret-command" / "command.log").read_text()
            self.assertIn("crash", log_text)
            self.assertIn("IsADirectoryError", log_text)
            self.assertNotIn("123-45-6789", log_text)

    def test_fallback_alert_when_cli_cannot_reply(self):
        with tempfile.TemporaryDirectory() as tempdir:
            temp = Path(tempdir)
            alert_log = temp / "alert.txt"
            fake_deliver = temp / "fake_deliver.py"
            fake_deliver.write_text("import sys\nopen(%r, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n" % str(alert_log))
            environment = dict(os.environ)
            environment.update({
                "MINERU_HOME": str(temp / "home"),
                # A directory as the outbox makes the CLI's send crash: the "could not reply" case.
                "SECRET_COMMAND_TELEGRAM_OUTBOX": str(temp),
                "SECRET_COMMAND_DELIVER_BIN": str(fake_deliver),
            })
            result = subprocess.run([str(RUN_SH), "123-45-6789"], env=environment, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            alert = alert_log.read_text()
            self.assertIn("--raw", alert)
            self.assertIn("/secret failed before it could reply", alert)
            self.assertNotIn("123-45-6789", alert)

    def test_no_fallback_on_success(self):
        with tempfile.TemporaryDirectory() as tempdir:
            temp = Path(tempdir)
            alert_log = temp / "alert.txt"
            fake_deliver = temp / "fake_deliver.py"
            fake_deliver.write_text("import sys\nopen(%r, 'a').write('called\\n')\n" % str(alert_log))
            environment = dict(os.environ)
            environment.update({
                "MINERU_HOME": str(temp / "home"),
                "SECRET_COMMAND_TELEGRAM_OUTBOX": str(temp / "outbox.txt"),
                "SECRET_COMMAND_DELIVER_BIN": str(fake_deliver),
            })
            result = subprocess.run([str(RUN_SH), "Not Valid"], env=environment, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(alert_log.exists())
            self.assertIn("/secret &lt;name&gt;", (temp / "outbox.txt").read_text())


if __name__ == "__main__":
    unittest.main()
