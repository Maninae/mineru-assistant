#!/usr/bin/env python3
"""Token lifecycle for the `/secret` store flow (lib/secret_tokens.py).

Covers: mint/check/redeem, check never consumes, redeem burns only on a successful write, replay, expiry,
re-mint invalidation, the pending cap, and the bad-token block (per device, global backstop, no consumption
or counting while blocked, expiry, manual clear, persistence, alert rate, operator's dead links not counted), malformed and non-string tokens, a corrupt state file, file modes, no raw token on disk, and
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
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import secret_tokens  # noqa: E402
from lib.secret_tokens import (  # noqa: E402
    BAD_TOKEN_LIMIT,
    BAD_TOKEN_WINDOW_SECONDS,
    BLOCK_REASON_DEVICE,
    BLOCK_REASON_MANY_DEVICES,
    BLOCK_REASON_MANY_MISSES,
    BLOCK_REASON_STATE_UNREADABLE,
    BLOCK_REASON_UNKNOWN_SOURCE,
    BLOCK_SECONDS,
    GLOBAL_BAD_TOKEN_LIMIT,
    GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES,
    GLOBAL_BLOCK_SCOPE,
    MAX_PENDING_TOKENS,
    MAX_TRACKED_SOURCES,
    TOKEN_TTL_SECONDS,
    SecretFormBlocked,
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


DEVICE_A = "100.64.0.11"
DEVICE_B = "100.64.0.22"


class BlockTest(TokenStoreTestBase):
    """Hard block on bad tokens: per source device when the source is known, global as the backstop."""

    def miss(self, source, count=BAD_TOKEN_LIMIT):
        return [self.store.check("x" * 43, source=source) for _ in range(count)]

    def test_ten_misses_block_that_device_only(self):
        token = self.store.mint("passport-number", False)
        results = self.miss(DEVICE_A)
        self.assertEqual([result.block_started is not None for result in results], [False] * (BAD_TOKEN_LIMIT - 1) + [True])
        event = results[-1].block_started
        self.assertEqual((event.scope, event.blocked_until, event.alert_due), (DEVICE_A, self.clock.now + BLOCK_SECONDS, True))
        blocked = self.store.check(token, source=DEVICE_A)
        self.assertIsNone(blocked.pending)
        self.assertTrue(blocked.blocked)
        self.assertFalse(self.store.redeem(token, self.record_write, source=DEVICE_A).token_valid)
        self.assertEqual(self.writes, [])
        self.assertIsNotNone(self.store.check(token, source=DEVICE_B).pending, "another device keeps working")
        self.assertEqual(self.store.redeem(token, self.record_write, source=DEVICE_B).pending.name, "passport-number")

    def test_blocked_request_neither_consumes_nor_counts_nor_extends(self):
        token = self.store.mint("passport-number", False)
        self.miss(DEVICE_A)
        for _ in range(BAD_TOKEN_LIMIT * 3):
            self.store.check(token, source=DEVICE_A)
            self.store.redeem(token, self.record_write, source=DEVICE_A)
            self.store.check("x" * 43, source=DEVICE_A)
        self.assertEqual(self.writes, [])
        self.assertIsNotNone(self.store.check(token, source=DEVICE_B).pending, "a blocked attempt must not consume the token")
        self.assertEqual(self.store.active_blocks().devices, {DEVICE_A: self.clock.now + BLOCK_SECONDS})

    def test_block_expires_and_the_count_starts_fresh(self):
        self.miss(DEVICE_A)
        self.clock.now += BLOCK_SECONDS
        token = self.store.mint("passport-number", False)
        self.assertIsNotNone(self.store.check(token, source=DEVICE_A).pending)
        self.assertIsNone(self.miss(DEVICE_A, 1)[0].block_started)
        self.assertFalse(self.store.check(token, source=DEVICE_A).blocked)

    def test_unknown_source_blocks_everyone(self):
        token = self.store.mint("passport-number", False)
        event = self.miss(None)[-1].block_started
        self.assertEqual(event.scope, GLOBAL_BLOCK_SCOPE)
        for source in (None, DEVICE_A, DEVICE_B):
            self.assertTrue(self.store.check(token, source=source).blocked)
        with self.assertRaises(SecretFormBlocked) as raised:
            self.store.mint("other-name", False)
        self.assertEqual(raised.exception.blocked_until, self.clock.now + BLOCK_SECONDS)

    def test_many_blocked_devices_escalate_to_global(self):
        events = []
        for index in range(GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES):
            events.append(self.miss("100.64.1.%d" % index)[-1].block_started)
        self.assertEqual(events[-1].scope, GLOBAL_BLOCK_SCOPE)
        self.assertTrue(self.store.check("y" * 43, source=DEVICE_B).blocked)

    def test_spread_out_misses_escalate_to_global(self):
        events = []
        for index in range(GLOBAL_BAD_TOKEN_LIMIT):
            event = self.store.check("x" * 43, source="100.64.2.%d" % index).block_started
            if event is not None:
                events.append(event)
        self.assertEqual([event.scope for event in events], [GLOBAL_BLOCK_SCOPE])
        self.assertTrue(self.store.check("y" * 43, source=DEVICE_B).blocked)

    def test_global_block_expires_and_can_be_cleared_by_hand(self):
        self.miss(None)
        self.clock.now += BLOCK_SECONDS
        self.assertFalse(self.store.check(self.store.mint("passport-number", False), source=DEVICE_A).blocked)
        self.miss(None)
        self.miss(DEVICE_B)
        self.store.clear_blocks()
        blocks = self.store.active_blocks()
        self.assertIsNone(blocks.global_until)
        self.assertEqual(blocks.devices, {})
        self.assertIsNotNone(self.store.check(self.store.mint("passport-number", False), source=DEVICE_B).pending)

    def test_block_survives_a_new_process(self):
        self.miss(DEVICE_A)
        fresh_store = SecretTokenStore(self.state_dir, clock=self.clock)
        self.assertTrue(fresh_store.check("y" * 43, source=DEVICE_A).blocked)

    def test_every_block_alerts_including_after_a_manual_clear(self):
        self.assertTrue(self.miss(DEVICE_A)[-1].block_started.alert_due)
        self.clock.now += BLOCK_SECONDS
        self.assertTrue(self.miss(DEVICE_A)[-1].block_started.alert_due, "a re-block after expiry alerts again")
        self.store.clear_blocks()
        self.assertTrue(self.miss(DEVICE_A)[-1].block_started.alert_due, "a block right after a manual clear alerts")
        self.assertTrue(self.miss(None)[-1].block_started.alert_due)

    def test_block_reason_says_what_happened(self):
        self.assertEqual(self.miss(DEVICE_A)[-1].block_started.reason, BLOCK_REASON_DEVICE)
        self.store.clear_blocks()
        self.assertEqual(self.miss(None)[-1].block_started.reason, BLOCK_REASON_UNKNOWN_SOURCE)
        self.store.clear_blocks()
        reasons = [self.miss("100.64.3.%d" % index)[-1].block_started.reason for index in range(GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES)]
        self.assertEqual(reasons[-1], BLOCK_REASON_MANY_DEVICES)
        self.store.clear_blocks()
        spread = [self.store.check("x" * 43, source="100.64.4.%d" % index).block_started for index in range(GLOBAL_BAD_TOKEN_LIMIT)]
        self.assertEqual(spread[-1].reason, BLOCK_REASON_MANY_MISSES)

    def test_unreadable_or_corrupt_state_blocks_everyone_instead_of_failing_open(self):
        token = self.store.mint("passport-number", False)
        self.miss(DEVICE_A)
        state_path = self.state_dir / "pending-tokens.json"
        for break_file in (lambda: state_path.write_text("{not json"), lambda: os.chmod(state_path, 0)):
            self.store.clear_blocks()
            self.store.mint("passport-number", False)
            break_file()
            result = self.store.check(token, source=DEVICE_B)
            self.assertTrue(result.blocked)
            self.assertEqual(stat.S_IMODE(os.stat(state_path).st_mode), 0o600)
            with self.assertRaises(SecretFormBlocked):
                self.store.mint("other-name", False)
            self.assertLessEqual(self.store.active_blocks().global_until, self.clock.now + BLOCK_SECONDS)

    def test_unreadable_state_block_is_reported_once_with_its_cause_and_expires(self):
        state_path = self.state_dir / "pending-tokens.json"
        self.store.mint("passport-number", False)
        state_path.write_text("{corrupt")
        with self.assertRaises(SecretFormBlocked) as raised:
            self.store.mint("passport-number", False)
        self.assertEqual(raised.exception.reason, BLOCK_REASON_STATE_UNREADABLE)
        self.assertIsInstance(json.loads(state_path.read_text()), dict, "the broken file is replaced at once")
        self.clock.now += 60
        with self.assertRaises(SecretFormBlocked) as again:
            self.store.mint("passport-number", False)
        self.assertEqual(again.exception.blocked_until, raised.exception.blocked_until, "re-minting must not extend it")
        self.clock.now += BLOCK_SECONDS
        self.assertIsNotNone(self.store.check(self.store.mint("passport-number", False)).pending)

    def test_unreadable_state_found_by_a_check_reports_the_block(self):
        self.store.mint("passport-number", False)
        (self.state_dir / "pending-tokens.json").write_text("[]")
        first = self.store.check("x" * 43, source=DEVICE_A)
        self.assertTrue(first.blocked)
        self.assertEqual((first.block_started.scope, first.block_started.reason), (GLOBAL_BLOCK_SCOPE, BLOCK_REASON_STATE_UNREADABLE))
        self.assertIsNone(self.store.check("x" * 43, source=DEVICE_A).block_started, "reported once")

    def test_block_applies_to_every_address_of_the_device(self):
        self.miss("fd7a:115c:a1e0::30")
        token = self.store.mint("passport-number", False)
        node_addresses = ("100.64.0.30", "fd7a:115c:a1e0::30")
        self.assertTrue(self.store.check(token, source="100.64.0.30", aliases=("fd7a:115c:a1e0::30",)).blocked)
        self.assertTrue(self.store.check(token, source="100.64.0.30", aliases=node_addresses).blocked,
                        "the node's IPv4 is blocked too once the directory lists both addresses")
        self.assertFalse(self.store.check(token, source="100.64.0.31", aliases=("fd7a:115c:a1e0::31",)).blocked)

    def test_transient_open_errors_are_raised_not_treated_as_corruption(self):
        import errno
        token = self.store.mint("passport-number", False)
        real_open = os.open
        def flaky_open(path, flags, *args):
            if str(path).endswith("pending-tokens.json") and not flags & os.O_WRONLY:
                raise OSError(errno.EMFILE, "Too many open files")
            return real_open(path, flags, *args)
        with mock.patch.object(secret_tokens.os, "open", flaky_open):
            with self.assertRaises(OSError):
                self.store.check(token, source=DEVICE_A)
        self.assertIsNotNone(self.store.check(token, source=DEVICE_A).pending, "links and blocks survive a transient error")
        self.assertIsNone(self.store.active_blocks().global_until)

    def test_pathologically_nested_state_fails_closed_and_is_replaced(self):
        state_path = self.state_dir / "pending-tokens.json"
        self.store.mint("passport-number", False)
        state_path.write_text("[" * 100000)
        self.assertTrue(self.store.check("x" * 43).blocked)
        self.assertIsInstance(json.loads(state_path.read_text()), dict)

    def test_clear_blocks_reports_a_repaired_state_file(self):
        self.store.mint("passport-number", False)
        (self.state_dir / "pending-tokens.json").write_text("{corrupt")
        self.assertTrue(self.store.clear_blocks())
        self.assertFalse(self.store.clear_blocks())

    def test_missing_state_file_is_not_a_block(self):
        self.assertFalse(self.store.check("x" * 43, source=DEVICE_A).blocked)

    def test_hand_edited_block_cannot_exceed_the_block_period(self):
        self.miss(DEVICE_A)
        state_path = self.state_dir / "pending-tokens.json"
        state = json.loads(state_path.read_text())
        state["blocked_until"] = 9e18
        state["sources"][DEVICE_A]["blocked_until"] = 9e18
        state_path.write_text(json.dumps(state))
        blocks = self.store.active_blocks()
        self.assertLessEqual(blocks.global_until, self.clock.now + BLOCK_SECONDS)
        self.assertLessEqual(blocks.devices[DEVICE_A], self.clock.now + BLOCK_SECONDS)

    def test_tracked_devices_are_bounded(self):
        for index in range(MAX_TRACKED_SOURCES * 3):
            self.clock.now += BAD_TOKEN_WINDOW_SECONDS  # spread out so no global escalation
            self.store.check("x" * 43, source="100.65.%d.%d" % (index // 250, index % 250))
        state = json.loads((self.state_dir / "pending-tokens.json").read_text())
        self.assertLessEqual(len(state["sources"]), MAX_TRACKED_SOURCES)

    def test_good_tokens_do_not_count(self):
        token = self.store.mint("passport-number", False)
        for _ in range(BAD_TOKEN_LIMIT * 2):
            result = self.store.check(token, source=DEVICE_A)
            self.assertIsNotNone(result.pending)
            self.assertIsNone(result.block_started)

    def test_operator_dead_links_do_not_count(self):
        used = self.store.mint("used-name", False)
        self.store.redeem(used, self.record_write, source=DEVICE_A)
        cancelled = self.store.mint("passport-number", False)
        self.store.mint("passport-number", False)
        expiring = self.store.mint("expiring-name", False)
        self.clock.now += TOKEN_TTL_SECONDS
        for _ in range(BAD_TOKEN_LIMIT * 2):
            for old_token in (used, cancelled, expiring):
                result = self.store.check(old_token, source=DEVICE_A)
                self.assertIsNone(result.pending)
                self.assertIsNone(result.block_started)
        self.assertFalse(self.store.check("y" * 43, source=DEVICE_A).blocked)

    def test_redeem_with_bad_token_counts(self):
        for _ in range(BAD_TOKEN_LIMIT - 1):
            self.assertIsNone(self.store.redeem("y" * 43, self.record_write, source=DEVICE_A).block_started)
        self.assertIsNotNone(self.store.redeem("y" * 43, self.record_write, source=DEVICE_A).block_started)
        self.assertEqual(self.writes, [])

    def test_non_finite_block_numbers_are_ignored(self):
        self.miss(DEVICE_A)
        state_path = self.state_dir / "pending-tokens.json"
        state = json.loads(state_path.read_text())
        state["blocked_until"] = float("nan")
        state["sources"][DEVICE_A]["blocked_until"] = float("inf")
        state_path.write_text(json.dumps(state))
        self.assertFalse(self.store.check("y" * 43, source=DEVICE_A).blocked)


class StorageTest(TokenStoreTestBase):
    def test_modes_and_no_raw_token_on_disk(self):
        token = self.store.mint("passport-number", False)
        self.assertEqual(stat.S_IMODE(os.stat(self.state_dir).st_mode), 0o700)
        for child in self.state_dir.iterdir():
            self.assertEqual(stat.S_IMODE(os.stat(child).st_mode), 0o600, child.name)
            self.assertNotIn(token.encode(), child.read_bytes())
        state = json.loads((self.state_dir / "pending-tokens.json").read_text())
        self.assertEqual(state["pending"][0]["token_sha256"], secret_tokens.hash_token(token))

    def test_corrupt_state_drops_tokens_and_blocks_for_one_period(self):
        token = self.store.mint("passport-number", False)
        (self.state_dir / "pending-tokens.json").write_text("{not json")
        self.assertIsNone(self.store.check(token).pending)
        self.clock.now += BLOCK_SECONDS
        self.assertIsNone(self.store.check(token).pending, "tokens in a corrupt file are gone for good")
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
        state["blocked_until"] = float("nan")
        state_path.write_text(json.dumps(state))
        self.assertIsNone(self.store.check(token).pending, "an infinite expiry must not make a never-expiring token")
        self.assertIsNotNone(self.store.check(self.store.mint("other-name", False)).pending)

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
