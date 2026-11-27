import unittest
from unittest.mock import patch

import email_reply_sync as SYNC


class EmailReplySyncStartupTests(unittest.TestCase):
    def test_six_minute_cadence_uses_worker_wait_without_browser(self):
        with patch.object(SYNC, '_INTERVAL', 360), patch.object(SYNC, '_stop') as stop, \
                patch.object(SYNC, 'sync_once') as sync:
            stop.is_set.return_value = False
            stop.wait.return_value = True
            SYNC._loop()
        sync.assert_called_once_with()
        stop.wait.assert_called_once_with(360)

    def test_worker_runs_sync_immediately_before_interval_wait(self):
        old_enabled = SYNC._ENABLED
        old_thread = SYNC._thread
        calls = []
        try:
            SYNC._ENABLED = True
            SYNC._thread = None
            SYNC._stop.clear()

            def fake_sync_once():
                calls.append("sync")
                SYNC._stop.set()
                return {"ok": True}

            with patch.object(SYNC, "sync_once", side_effect=fake_sync_once):
                SYNC.start()
                SYNC._thread.join(timeout=1.0)

            self.assertEqual(calls, ["sync"])
            self.assertFalse(SYNC._thread.is_alive())
        finally:
            SYNC._stop.set()
            SYNC._ENABLED = old_enabled
            SYNC._thread = old_thread


if __name__ == "__main__":
    unittest.main()
