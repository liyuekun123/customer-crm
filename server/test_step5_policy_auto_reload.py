"""Unit tests for 4193 idle policy auto-reload and 4180 Step5 read-only self-recovery."""
from __future__ import annotations

import fcntl
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("CRM_TEST_MODE", "1")

import multi_sales_step5_scheduler as SCHED
import release_drain as DRAIN
import step5_readonly_recovery_watchdog as WATCHDOG


class Step5PolicyAutoReloadTests(unittest.TestCase):
    def test_4193_reloader_debounces_checks_idle_and_signals_once(self):
        signals: list[str] = []
        stat_val = [(100, 500)]
        idle_flag = [False]

        reloader = SCHED.PolicyAutoReloader(
            debounce_ticks=2,
            stat_fn=lambda: tuple(stat_val),
            idle_fn=lambda: idle_flag[0],
            supervised_fn=lambda: True,
            signal_fn=lambda: signals.append("SIGTERM"),
        )

        # First observation of changed stat must debounce (not restart mid-edit)
        self.assertEqual(reloader.observe_stale(), "debouncing")
        self.assertEqual(signals, [])

        # If file keeps changing, debounce resets cleanly
        stat_val[0] = (101, 505)
        self.assertEqual(reloader.observe_stale(), "debouncing")
        self.assertEqual(signals, [])

        # Stable on 2nd tick, but hub busy (active SMTP/IMAP flock) -> waits cleanly
        self.assertEqual(reloader.observe_stale(), "busy_wait")
        self.assertEqual(signals, [])

        # Once idle -> triggers exactly ONE SIGTERM for launchd respawn
        idle_flag[0] = True
        self.assertEqual(reloader.observe_stale(), "reloading")
        self.assertEqual(signals, ["SIGTERM"])
        self.assertEqual(reloader.observe_stale(), "already_reloading")
        self.assertEqual(len(signals), 1)

    def test_4193_reloader_never_fires_in_unsupervised_or_test_mode(self):
        signals: list[str] = []
        reloader = SCHED.PolicyAutoReloader(
            debounce_ticks=2,
            stat_fn=lambda: ((1, 1),),
            idle_fn=lambda: True,
            supervised_fn=lambda: False,
            signal_fn=lambda: signals.append("SIGTERM"),
        )
        self.assertEqual(reloader.observe_stale(), "not_supervised")
        self.assertEqual(signals, [])

    def test_idle_for_reload_respects_flock_and_release_drain_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Clean empty dir -> idle
            self.assertTrue(SCHED.idle_for_reload("hub", root=root))

            # Holding a shared lock (active HTTP/SMTP/IMAP request) -> NOT idle
            _, lock_path = DRAIN.paths("hub", root=root)
            fd = DRAIN.open_lock(lock_path)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self.assertFalse(SCHED.idle_for_reload("hub", root=root))
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            # Release hold marker active -> NOT idle
            marker, _ = DRAIN.paths("hub", root=root)
            marker.write_text("req-123")
            self.assertFalse(SCHED.idle_for_reload("hub", root=root))
            marker.unlink()
            self.assertTrue(SCHED.idle_for_reload("hub", root=root))

    def test_4180_readonly_recovery_requires_two_consecutive_ready_and_no_drain(self):
        signals: list[str] = []
        states = iter(["hold", "ready", "hold", "ready", "ready"])
        holding = [False]
        ctrl = WATCHDOG.ReadonlyRecoveryController(
            required_consecutive=2,
            ready_fn=lambda: next(states),
            holding_fn=lambda: holding[0],
            signal_fn=lambda: signals.append("SIGTERM"),
        )
        self.assertEqual(ctrl.poll_once(), "not_ready")
        self.assertEqual(ctrl.poll_once(), "confirming")
        # Intervening hold resets consecutive counter
        self.assertEqual(ctrl.poll_once(), "not_ready")
        self.assertEqual(ctrl.consecutive_ready, 0)

        # Drain hold blocks polling without signaling
        holding[0] = True
        self.assertEqual(ctrl.poll_once(), "drain_hold")
        holding[0] = False

        # Two consecutive 'ready' -> triggers clean launchd respawn
        self.assertEqual(ctrl.poll_once(), "confirming")
        self.assertEqual(signals, [])
        self.assertEqual(ctrl.poll_once(), "restarting")
        self.assertEqual(signals, ["SIGTERM"])
        self.assertEqual(ctrl.poll_once(), "already_triggered")

    def test_is_readonly_hold_mode_off_when_cutover_enabled_or_test_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "step5_transition_hold.active"
            marker.write_text("lanjing-step5-legacy-scanners-held-v1\n")
            old_env = {
                k: os.environ.get(k)
                for k in (
                    "CRM_TEST_MODE",
                    "CRM_LAUNCHD_MANAGED",
                    "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED",
                    "LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED",
                )
            }
            try:
                # Test mode -> always False
                os.environ["CRM_TEST_MODE"] = "1"
                os.environ["CRM_LAUNCHD_MANAGED"] = "1"
                os.environ.pop("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED", None)
                self.assertFalse(WATCHDOG.is_readonly_hold_mode(marker_path=marker))

                # Production launchd without cutover -> True (watchdog activates!)
                os.environ["CRM_TEST_MODE"] = "0"
                self.assertTrue(WATCHDOG.is_readonly_hold_mode(marker_path=marker))

                # Production launchd WITH full cutover -> False (normal mode, watchdog idle)
                os.environ["LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED"] = "1"
                os.environ["LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED"] = "1"
                self.assertFalse(WATCHDOG.is_readonly_hold_mode(marker_path=marker))
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
