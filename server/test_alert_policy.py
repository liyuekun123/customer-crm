import os
import tempfile
import unittest

import alert_policy as AP
import db
import notification_service as NS


class AlertPolicyTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="alert-policy-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_must_alert_enforces_minimum_severity(self):
        ai = AP.classify("agent_ai_failure", "info")
        self.assertEqual(ai["action"], "alert")
        self.assertEqual(ai["severity"], "error")
        cancel = AP.classify("whatsapp_cancel_failed", "info")
        self.assertEqual(cancel["action"], "alert")
        self.assertEqual(cancel["severity"], "warning")

    def test_normal_business_states_are_explicitly_suppressed(self):
        for kind in (
            "normal_no_reply",
            "normal_pause",
            "low_frequency",
            "task_auto_close",
            "contact_research_no_result",
        ):
            with self.subTest(kind=kind):
                out = AP.classify(kind, "warning")
                self.assertEqual(out["action"], "suppress")

    def test_suppressed_notification_is_not_persisted(self):
        out = NS.upsert_notification(
            self.conn,
            dedupe_key="normal-no-reply:CUS-X",
            kind="normal_no_reply",
            severity="warning",
            title="Should not alert",
        )
        self.conn.commit()
        self.assertTrue(out["suppressed"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM crm_notifications"
            ).fetchone()[0],
            0,
        )

    def test_unknown_kind_is_preserved_for_visibility(self):
        out = NS.upsert_notification(
            self.conn,
            dedupe_key="future-safety-signal:1",
            kind="future_safety_signal",
            severity="warning",
            title="Future signal",
        )
        self.conn.commit()
        self.assertFalse(bool(out.get("suppressed")))
        row = self.conn.execute(
            "SELECT * FROM crm_notifications WHERE dedupe_key=?",
            ("future-safety-signal:1",),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "future_safety_signal")


if __name__ == "__main__":
    unittest.main()
