#!/usr/bin/env python3
"""Token lifecycle for the `/secret` store flow (lib/secret_tokens.py).

Covers: mint/check/redeem, check never consumes, redeem burns only on a successful write, replay, expiry,
re-mint invalidation, the pending cap, the bad-token alarm (counts misses, alerts at most hourly, never
blocks a valid link or minting; replays of used or expired links do not count), malformed and non-string tokens, a corrupt state file, file modes, no raw token on disk, and
concurrent redeems writing at most once.

Run: /usr/bin/python3 -m pytest tests/test_secret_tokens.py -q
"""

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import secret_tokens  # noqa: E402
from lib.secret_tokens import (  # noqa: E402
    BAD_TOKEN_ALERT_MIN_INTERVAL_SECONDS,
    BAD_TOKEN_LIMIT,
    MAX_PENDING_TOKENS,
    TOKEN_TTL_SECONDS,
    SecretTokenStore,
)


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class TokenStoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tempdir.name) / "cache" / "secret-command"
        self.clock = FakeClock()
        self.store = SecretTokenStore(self.state_dir, clock=self.clock)
        self.writes = []

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def record_write(self, pending) -> bool:
        self.writes.append(pending.name)
        return True


class LifecycleTest(TokenStoreTestBase):
    def test_token_is_256_bits_urlsafe(self):
        token = self.store.mint("passport-number", False)
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")

    def test_check_returns_grant_and_never_consumes(self):
        token = self.store.mint("passport-number", True)
        for _ in range(3):
            token_check = self.store.check(token)
            self.assertEqual(token_check.pending.name, "passport-number")
            self.assertTrue(token_check.pending.replaces_existing)
        self.assertIsNotNone(self.store.redeem(token, self.record_write).pending)

    def test_redeem_burns_token_and_replay_fails(self):
        token = self.store.mint("passport-number", False)
        first = self.store.redeem(token, self.record_write)
        self.assertEqual(first.pending.name, "passport-number")
        second = self.store.redeem(token, self.record_write)
        self.assertIsNone(second.pending)
        self.assertFalse(second.token_valid)
        self.assertIsNone(self.store.check(token).pending)
        self.assertEqual(self.writes, ["passport-number"])

    def test_failed_write_keeps_token(self):
        token = self.store.mint("passport-number", False)
        failed = self.store.redeem(token, lambda pending: False)
        self.assertTrue(failed.token_valid)
        self.assertIsNone(failed.pending)
        self.assertIsNotNone(self.store.redeem(token, self.record_write).pending)

    def test_expiry_is_enforced(self):
        token = self.store.mint("passport-number", False)
        self.clock.now += TOKEN_TTL_SECONDS - 1
        self.assertIsNotNone(self.store.check(token).pending)
        self.clock.now += 1
        self.assertIsNone(self.store.check(token).pending)
        self.assertFalse(self.store.redeem(token, self.record_write).token_valid)
        self.assertEqual(self.writes, [])

    def test_remint_same_name_invalidates_old_token(self):
        old_token = self.store.mint("passport-number", False)
        new_token = self.store.mint("passport-number", False)
        self.assertIsNone(self.store.check(old_token).pending)
        self.assertIsNotNone(self.store.check(new_token).pending)

    def test_pending_tokens_are_capped_oldest_first(self):
        tokens = [self.store.mint("name-%d" % index, False) for index in range(MAX_PENDING_TOKENS + 2)]
        self.assertIsNone(self.store.check(tokens[0]).pending)
        self.assertIsNone(self.store.check(tokens[1]).pending)
        for token in tokens[2:]:
            self.assertIsNotNone(self.store.check(token).pending)

    def test_token_bound_to_its_name(self):
        token_a = self.store.mint("alpha-name", False)
        self.store.mint("beta-name", False)
        self.assertEqual(self.store.redeem(token_a, self.record_write).pending.name, "alpha-name")
        self.assertEqual(self.writes, ["alpha-name"])

    def test_invalid_name_refused(self):
        for bad_name in ("", "Upper", "-lead", "a/b", "../x", "a" * 65, "with space"):
            with self.assertRaises(ValueError):
                self.store.mint(bad_name, False)

    def test_malformed_and_non_string_tokens_are_misses(self):
        self.store.mint("passport-number", False)
        for bad_token in (None, 12, ["x"], {"a": 1}, "", "short", "!" * 43, "a" * 44):
            self.assertIsNone(self.store.check(bad_token).pending)


class BadTokenAlarmTest(TokenStoreTestBase):
    """Bad tokens are counted and alarm (at most hourly); they never block a valid link or minting.

    A 256-bit token cannot be guessed, so a block would protect nothing and would hand any tailnet device a
    way to keep /secret unusable (both audit rounds demonstrated that).
    """

    def miss_until_limit(self):
        return [self.store.check("x" * 43) for _ in range(BAD_TOKEN_LIMIT)]

    def test_limit_raises_alarm_once(self):
        results = self.miss_until_limit()
        self.assertEqual([result.limit_reached for result in results], [False] * (BAD_TOKEN_LIMIT - 1) + [True])
        self.assertTrue(results[-1].alert_due)

    def test_valid_links_and_minting_survive_any_number_of_misses(self):
        token = self.store.mint("passport-number", False)
        for _ in range(BAD_TOKEN_LIMIT * 20):
            self.store.check("x" * 43)
            self.store.redeem("y" * 43, self.record_write)
        self.assertIsNotNone(self.store.check(token).pending)
        self.assertIsNotNone(self.store.check(self.store.mint("other-name", False)).pending)
        self.assertEqual(self.store.redeem(token, self.record_write).pending.name, "passport-number")

    def test_alert_at_most_once_per_interval(self):
        self.assertTrue(self.miss_until_limit()[-1].alert_due)
        second = self.miss_until_limit()[-1]
        self.assertTrue(second.limit_reached)
        self.assertFalse(second.alert_due)
        self.clock.now += BAD_TOKEN_ALERT_MIN_INTERVAL_SECONDS
        self.assertTrue(self.miss_until_limit()[-1].alert_due)

    def test_sustained_attacker_gets_few_alerts_and_operator_always_succeeds(self):
        alerts = 0
        operator_successes = 0
        for minute in range(6 * 60):
            for _ in range(60):  # one forged request every second
                self.clock.now += 1
                alerts += int(self.store.check("x" * 43).alert_due)
            if minute % 60 == 30:
                token = self.store.mint("passport-number", False)
                if self.store.redeem(token, self.record_write).pending is not None:
                    operator_successes += 1
        self.assertLessEqual(alerts, 7)
        self.assertEqual(operator_successes, 6)

    def test_good_tokens_do_not_count(self):
        token = self.store.mint("passport-number", False)
        for _ in range(BAD_TOKEN_LIMIT * 2):
            self.assertIsNotNone(self.store.check(token).pending)
            self.assertFalse(self.store.check(token).limit_reached)

    def test_replaying_a_just_used_token_does_not_count(self):
        token = self.store.mint("passport-number", False)
        self.assertIsNotNone(self.store.redeem(token, self.record_write).pending)
        for _ in range(BAD_TOKEN_LIMIT * 2):
            self.assertIsNone(self.store.check(token).pending)
            result = self.store.redeem(token, self.record_write)
            self.assertFalse(result.token_valid)
            self.assertFalse(result.limit_reached)
        self.assertEqual(self.writes, ["passport-number"])

    def test_tapping_an_expired_link_does_not_count(self):
        token = self.store.mint("passport-number", False)
        self.clock.now += TOKEN_TTL_SECONDS
        for _ in range(BAD_TOKEN_LIMIT * 2):
            result = self.store.check(token)
            self.assertIsNone(result.pending)
            self.assertFalse(result.limit_reached)

    def test_tapping_a_link_cancelled_by_remint_or_cap_does_not_count(self):
        cancelled = self.store.mint("passport-number", False)
        self.store.mint("passport-number", False)
        evicted = self.store.mint("name-0", False)
        for index in range(1, MAX_PENDING_TOKENS + 1):
            self.store.mint("name-%d" % index, False)
        for _ in range(BAD_TOKEN_LIMIT * 2):
            for old_token in (cancelled, evicted):
                result = self.store.check(old_token)
                self.assertIsNone(result.pending)
                self.assertFalse(result.limit_reached)

    def test_redeem_with_bad_token_counts(self):
        for _ in range(BAD_TOKEN_LIMIT - 1):
            self.assertFalse(self.store.redeem("y" * 43, self.record_write).limit_reached)
        self.assertTrue(self.store.redeem("y" * 43, self.record_write).limit_reached)
        self.assertEqual(self.writes, [])


class StorageTest(TokenStoreTestBase):
    def test_modes_and_no_raw_token_on_disk(self):
        token = self.store.mint("passport-number", False)
        self.assertEqual(stat.S_IMODE(os.stat(self.state_dir).st_mode), 0o700)
        for child in self.state_dir.iterdir():
            self.assertEqual(stat.S_IMODE(os.stat(child).st_mode), 0o600, child.name)
            self.assertNotIn(token.encode(), child.read_bytes())
        state = json.loads((self.state_dir / "pending-tokens.json").read_text())
        self.assertEqual(state["pending"][0]["token_sha256"], secret_tokens.hash_token(token))

    def test_corrupt_state_reads_as_empty(self):
        token = self.store.mint("passport-number", False)
        (self.state_dir / "pending-tokens.json").write_text("{not json")
        self.assertIsNone(self.store.check(token).pending)
        fresh = self.store.mint("passport-number", False)
        self.assertIsNotNone(self.store.check(fresh).pending)

    def test_hand_edited_non_hex_hash_is_ignored_not_a_crash(self):
        token = self.store.mint("passport-number", False)
        state_path = self.state_dir / "pending-tokens.json"
        state = json.loads(state_path.read_text())
        state["pending"].append({"name": "odd-name", "token_sha256": "\u00e9" * 64, "expires_at": self.clock.now + 60})
        state["retired"] = [{"token_sha256": "\u00e9" * 64, "forget_at": self.clock.now + 60}]
        state_path.write_text(json.dumps(state))
        self.assertIsNotNone(self.store.check(token).pending)
        self.assertIsNone(self.store.check("w" * 43).pending)

    def test_non_finite_numbers_in_state_are_ignored(self):
        token = self.store.mint("passport-number", False)
        state_path = self.state_dir / "pending-tokens.json"
        state = json.loads(state_path.read_text())
        state["pending"][0]["expires_at"] = float("inf")
        state["last_alert_at"] = float("nan")
        state_path.write_text(json.dumps(state))
        self.assertIsNone(self.store.check(token).pending, "an infinite expiry must not make a never-expiring token")
        self.assertTrue([self.store.check("x" * 43) for _ in range(BAD_TOKEN_LIMIT)][-1].alert_due, "a NaN alert stamp must not silence the alarm")

    def test_symlinked_state_dir_refused(self):
        real_dir = Path(self.tempdir.name) / "elsewhere"
        real_dir.mkdir()
        link_dir = Path(self.tempdir.name) / "linked"
        link_dir.symlink_to(real_dir)
        with self.assertRaises(PermissionError):
            SecretTokenStore(link_dir).mint("passport-number", False)

    def test_existing_loose_dir_is_tightened(self):
        self.state_dir.mkdir(parents=True)
        os.chmod(self.state_dir, 0o755)
        self.store.mint("passport-number", False)
        self.assertEqual(stat.S_IMODE(os.stat(self.state_dir).st_mode), 0o700)

    def test_concurrent_redeems_write_once(self):
        store = SecretTokenStore(self.state_dir)  # real clock
        token = store.mint("passport-number", False)
        write_count = []
        start = threading.Barrier(6)

        def slow_write(pending) -> bool:
            write_count.append(pending.name)
            time.sleep(0.05)
            return True

        def worker() -> None:
            start.wait()
            SecretTokenStore(self.state_dir).redeem(token, slow_write)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(write_count, ["passport-number"])


if __name__ == "__main__":
    unittest.main()
