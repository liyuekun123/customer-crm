"""M732 mailbox activation provenance, only fictional employees/temp SQLite."""
from __future__ import annotations

import unittest

import multi_sales_mailbox_enable_history_m732 as HISTORY
from test_multi_sales_m728_smtp_contract import FutureSMTPIdentityTests


class FormalMailboxEnableHistoryTests(unittest.TestCase):
    def setUp(self):
        fixture=FutureSMTPIdentityTests(
            "test_pair_contract_does_not_change_queues_or_formal_db")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        conn=fixture.fixture.conn
        conn.execute("""CREATE TABLE IF NOT EXISTS change_log(
            id INTEGER PRIMARY KEY,entity TEXT NOT NULL,
            entity_id TEXT NOT NULL,field TEXT NOT NULL,
            old_value TEXT,new_value TEXT,changed_at TEXT)""")
        conn.commit()
        self.conn=conn

    def inspect(self,index):
        actor,account=self.fx.accounts[index]
        return HISTORY.inspect(self.fx.db,actor,account)

    def test_disabled_default_without_audit_does_not_prove_reason(self):
        self.conn.execute(
            "UPDATE channel_accounts SET enabled=0 WHERE id='mail_alex_lanjing'")
        self.conn.commit()
        result=self.inspect(0)
        self.assertEqual(result["schema_default_enabled"],0)
        self.assertEqual(result["classification"],
                         "disabled_with_no_logged_enable_transition")
        self.assertEqual(result["logged_enabled_transitions"],0)
        self.assertFalse(result["original_reason_proved"])
        self.assertFalse(result["can_send"])
        self.assertFalse(result["should_enable_automatically"])

    def test_logged_iris_enable_is_evidence_not_smtp_permission(self):
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,
               old_value,new_value,changed_at)
               VALUES('channel_accounts','mail_iris','enabled',
                      '0','1','2026-11-02 18:50:44')""")
        self.conn.commit()
        result=self.inspect(1)
        self.assertEqual(result["classification"],"enabled_with_logged_transition")
        self.assertEqual(result["logged_enabled_transitions"],1)
        self.assertEqual(result["latest_logged_transition_time"],
                         "2026-11-02 18:50:44")
        self.assertFalse(result["can_send"])

    def test_logged_disable_is_distinct_from_unlogged_default(self):
        self.conn.execute(
            "UPDATE channel_accounts SET enabled=0 WHERE id='mail_iris'")
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,
               old_value,new_value,changed_at)
               VALUES('channel_accounts','mail_iris','enabled',
                      '1','0','2026-11-03 12:00:00')""")
        self.conn.commit()
        self.assertEqual(self.inspect(1)["classification"],
                         "disabled_with_logged_transition")

    def test_audit_mismatch_never_auto_repairs(self):
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,
               old_value,new_value,changed_at)
               VALUES('channel_accounts','mail_iris','enabled',
                      '1','0','2026-11-03 12:00:00')""")
        self.conn.commit()
        result=self.inspect(1)
        self.assertEqual(result["classification"],
                         "current_state_differs_from_latest_audit")
        self.assertFalse(result["audit_state_consistent"])
        self.assertFalse(result["should_enable_automatically"])
        self.assertEqual(
            self.conn.execute("SELECT enabled FROM channel_accounts WHERE id='mail_iris'"
            ).fetchone()[0],1)

    def test_wrong_employee_cannot_retrieve_status(self):
        with self.assertRaises(HISTORY.EnableHistoryError):
            HISTORY.inspect(self.fx.db,self.fx.accounts[1][0],
                            self.fx.accounts[0][1])

    def test_pair_report_cannot_be_used_as_release(self):
        report=HISTORY.inspect_pair(self.fx.db,self.fx.accounts)
        self.assertTrue(report["ok"])
        self.assertEqual(report["automatic_enable_changes"],0)
        self.assertFalse(report["can_send"])
        self.assertFalse(report["old_physical_mail_transport_changed"])

    def test_read_only_audit_does_not_touch_temp_production_analog(self):
        before=self.fx.db.stat().st_mtime_ns
        self.inspect(0)
        self.inspect(1)
        self.assertEqual(before,self.fx.db.stat().st_mtime_ns)


if __name__=="__main__":
    unittest.main()
