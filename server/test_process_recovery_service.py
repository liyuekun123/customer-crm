import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import process_recovery_service as P


class ProcessRecoveryServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "process-state.json"
        fd, self.db_path = tempfile.mkstemp(prefix="process-recovery-", suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        conn = db.get_conn(self.db_path)
        db.init_db(conn)
        conn.close()
        self.state_patch = patch.object(P, "STATE_PATH", self.state)
        self.conn_patch = patch.object(P, "get_conn", lambda: db.get_conn(self.db_path))
        self.state_patch.start()
        self.conn_patch.start()

    def tearDown(self):
        self.state_patch.stop()
        self.conn_patch.stop()
        self.tmp.cleanup()
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def test_clean_shutdown_does_not_raise_recovery_notice(self):
        first = P.mark_startup()
        self.assertFalse(first["recovered_unclean_exit"])
        P.mark_shutdown()
        second = P.mark_startup()
        self.assertFalse(second["recovered_unclean_exit"])

    def test_unclean_previous_running_state_creates_warning(self):
        P.mark_startup()
        second = P.mark_startup()
        self.assertTrue(second["recovered_unclean_exit"])
        conn = db.get_conn(self.db_path)
        row = conn.execute(
            "SELECT * FROM crm_notifications WHERE dedupe_key='crm-process:auto-recovered'"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "crm_process_recovered")
        self.assertEqual(row["severity"], "warning")


if __name__ == "__main__":
    unittest.main()
