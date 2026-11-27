"""M6-12 overdue revoked draft alert and mixed-worker role boundary.
Temporary fake buyer records only. Does not invoke real orchestrator run_once.
"""
import os
import sqlite3
import unittest
from unittest.mock import patch

import cadence_revoked_alert_service as ALERT
import web_push_service as PUSH
import multi_sales_push_scope as SCOPE
import worker_orchestrator_service as WORKER
from test_cadence_revoked_monitor import RevokedCadenceHealthTests


class RevokedAlertTests(RevokedCadenceHealthTests):
    def test_future_and_one_hour_grace_have_no_alert(self):
        count=self.c.execute("SELECT count(*) FROM crm_notifications").fetchone()[0]
        earlier=ALERT.reconcile(self.c,as_of="2026-10-29 18:00:00")
        self.assertEqual(earlier["created"],0)
        ontime=ALERT.reconcile(self.c,as_of="2026-11-02 10:59:00")
        self.assertEqual(ontime["due_unrecovered"],0)
        self.assertEqual(self.c.execute(
            "SELECT count(*) FROM crm_notifications").fetchone()[0],count)
        self.assertEqual(self.c.execute(
            "SELECT count(*) FROM email_outbox WHERE status!='cancelled'").fetchone()[0],0)

    def test_alert_once_and_recover_without_repeating_or_resending(self):
        first=ALERT.reconcile(self.c,as_of="2026-11-02 11:01:00")
        self.assertEqual(first["created"],2)
        self.assertEqual(first["messages_sent"],False)
        self.assertEqual(first["auto_draft_created"],False)
        self.c.commit()
        again=ALERT.reconcile(self.c,as_of="2026-11-02 11:05:00")
        self.assertEqual(again["created"],0)
        self.assertEqual(again["unchanged"],2)
        self.assertEqual(self.c.execute(
            "SELECT MAX(occurrence_count) FROM crm_notifications").fetchone()[0],1)
        self.c.execute(
            """INSERT INTO email_outbox(
                id,task_id,customer_id,status,approval_status)
                VALUES('NEW-b','TASK-b','CUS-b','awaiting_approval','awaiting_approval')""")
        self.c.commit()
        recovered=ALERT.reconcile(self.c,as_of="2026-11-02 11:30:00")
        self.assertEqual(recovered["resolved"],1)
        self.assertEqual(self.c.execute(
            """SELECT is_resolved FROM crm_notifications
                WHERE dedupe_key='cadence:revoked_missing:TASK-b'""").fetchone()[0],1)
        self.c.execute("UPDATE email_outbox SET status='cancelled',approval_status='revoked' "
                       "WHERE id='NEW-b'")
        self.c.commit()
        reactivated=ALERT.reconcile(self.c,as_of="2026-11-02 12:10:00")
        self.assertEqual(reactivated["created"],1)
        self.assertEqual(self.c.execute(
            """SELECT occurrence_count FROM crm_notifications
                WHERE dedupe_key='cadence:revoked_missing:TASK-b'""").fetchone()[0],2)

    def test_push_alert_scoped_to_current_owner_and_resolved_on_recovery(self):
        ALERT.reconcile(self.c,as_of="2026-11-02 11:01:00")
        self.c.commit()
        sources=PUSH._active_sources(self.c)
        self.assertEqual(len([key for key in sources if key.startswith("needs-human:cadence:")]),2)
        PUSH.reconcile_sources(self.c,queue=False)
        self.c.commit()
        notice_id=self.c.execute(
            """SELECT id FROM crm_notifications
               WHERE dedupe_key='cadence:revoked_missing:TASK-b'""").fetchone()[0]
        key="needs-human:cadence:"+notice_id
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            self.assertTrue(SCOPE.source_visible(self.c,"usr_b",key))
            self.assertFalse(SCOPE.source_visible(self.c,"usr_c",key))
            self.c.execute("UPDATE customers SET owner_user_id='usr_c' WHERE id='CUS-b'")
            self.c.commit()
            self.assertFalse(SCOPE.source_visible(self.c,"usr_b",key))
            self.assertTrue(SCOPE.source_visible(self.c,"usr_c",key))
        self.c.execute("UPDATE tasks SET status='done' WHERE id='TASK-b'")
        self.c.commit()
        self.assertFalse(SCOPE.source_visible(self.c,"usr_c",key))

    def test_multiuser_mixed_worker_disallowed_without_company_discovery_mutation(self):
        def conn():
            c=sqlite3.connect(self.path)
            c.row_factory=sqlite3.Row
            return c
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
             patch.object(WORKER,"get_conn",side_effect=conn), \
             patch.object(WORKER.TASK_WORK_SYNC,"run_once",
                          side_effect=AssertionError("Unexpected worker run")):
            output=WORKER._step_general_task_worker(10)
        self.assertTrue(output["commercial_mutations_blocked"])
        self.assertFalse(output["sent"])
        self.assertTrue(output["company_discovery_lane_untouched"])
        self.assertEqual(output["personal_followup_preflight"]["drafts_created"],0)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE status!='cancelled'").fetchone()[0],0)

    def test_multiuser_stale_reconciler_runs_alerts_only(self):
        def conn():
            c=sqlite3.connect(self.path)
            c.row_factory=sqlite3.Row
            return c
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}), \
             patch.object(WORKER,"get_conn",side_effect=conn), \
             patch.object(WORKER.CADENCE_SYNC,"reconcile_all",
                          side_effect=AssertionError("No legacy shared sender access")):
            outcome=WORKER._step_resolve_stale_drafts(5)
        self.assertTrue(outcome["commercial_mutations_blocked"])
        self.assertFalse(outcome["sent"])
        self.assertIn("revoked_followup_alerts",outcome)


if __name__=="__main__":
    unittest.main()
