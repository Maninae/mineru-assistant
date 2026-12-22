#!/usr/bin/env python3
"""Regression tests for the web app nits of security audit round 7 (test_r7_<id>_...).

- n34 the in-memory lockout floor (a failure whose write failed) is dropped once its window
      has expired and the operator reset the file (deleted or rewrote it); a state dir that
      still refuses writes keeps it.
- n36 up to 32 presented `mineru_unlock` values are checked.
S15 and n35 are browser behaviour: frontend/drive_r6_modeswitch.py (test_r7_s15_*, test_r7_n35_*).

Run: python3 -m pytest tests/test_chat_security_round7.py -q
"""

import errno
import os
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_security_round3 import Round3Base  # noqa: E402

import unlock_gate  # noqa: E402


class R7N34FloorTest(Round3Base):
    def record_failures_with_writes_refused(self, count):
        with mock.patch.object(unlock_gate, "save_lockout_state", side_effect=OSError(errno.EROFS, "read-only")):
            for _ in range(count):
                unlock_gate.record_failed_unlock()

    def expire_the_floor(self):
        floor = getattr(unlock_gate, "UNSAVED_LOCKOUT_STATE", None)
        self.assertIsNotNone(floor)
        floor["locked_until"] = time.time() - 1

    def test_r7_n34_the_floor_goes_after_the_operator_deletes_the_file(self):
        unlock_gate.reset_lockout()
        self.record_failures_with_writes_refused(4)
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 4.0)
        self.expire_the_floor()
        unlock_gate.UNLOCK_LOCKOUT_PATH.unlink()   # the documented operator reset
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 0.0)
        self.assertIsNone(unlock_gate.current_lockout_retry_after())

    def test_r7_n34_the_floor_goes_after_the_operator_rewrites_the_file(self):
        unlock_gate.reset_lockout()
        self.record_failures_with_writes_refused(4)
        self.expire_the_floor()
        time.sleep(0.02)
        unlock_gate.save_lockout_state({"fail_count": 0.0, "locked_until": 0.0})   # hand-edited back to zero
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 0.0)

    def test_r7_n34_a_still_read_only_state_keeps_the_floor(self):
        unlock_gate.reset_lockout()
        old = time.time() - 3600
        os.utime(str(unlock_gate.UNLOCK_LOCKOUT_PATH), (old, old))   # untouched since before the failures
        self.record_failures_with_writes_refused(4)
        self.expire_the_floor()
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 4.0)   # no free attempts re-opened
        self.record_failures_with_writes_refused(1)
        self.assertIsNotNone(unlock_gate.current_lockout_retry_after())   # the 5th still opens a window
        unlock_gate.reset_lockout()


class R7N36CookieCapTest(Round3Base):
    def test_r7_n36_a_valid_cookie_after_20_planted_ones_is_accepted(self):
        planted = "; ".join("%s=%s" % (unlock_gate.UNLOCK_COOKIE_NAME, ("P%02d" % index) * 14) for index in range(20))
        status = self.get("/api/chat/events?tail=1", headers={"Cookie": planted + "; " + self.cookie}, cookie=False)[0]
        self.assertEqual(status, 200)
        self.assertEqual(unlock_gate.MAX_PRESENTED_UNLOCK_COOKIES, 32)
