"""M741 fake-only queue/approval correspondence and no-replay regression."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import multi_sales_legacy_handoff_audit_m741 as M

OWNER="usr_fake_alex"
ACCOUNT="mail_fake_alex"
SENDER="alex@example.test"
MAIL_ID="EML-FICT-PENDING-1"
BUYER="buyer@example.test"
DIGEST="a"*64
AT=datetime.fromisoformat("2026-11-05T10:00:00+08:00")


class FakeLegacyQueueAuditTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="m741_fake_")
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        self.db=root/"crm.db"
        self.phy=root/"old_queue.db"
        self.c=sqlite3.connect(self.db)
        self.q=sqlite3.connect(self.phy)
        self.addCleanup(self.c.close)
        self.addCleanup(self.q.close)
        self.c.execute("""CREATE TABLE email_outbox(
            id TEXT PRIMARY KEY,customer_id TEXT,task_id TEXT,status TEXT,
            approval_status TEXT,approved_by TEXT,approved_at TEXT,
            approved_by_user_id TEXT,content_hash TEXT,approved_content_hash TEXT,
            send_at_beijing TEXT,email_mcp_msgid TEXT,to_addr TEXT,cc TEXT,
            sales_owner_user_id TEXT,mailbox_account_id TEXT,sent_at TEXT,
            smtp_message_id TEXT)""")
        self.c.execute("""CREATE TABLE tasks(
            id TEXT PRIMARY KEY,customer_id TEXT,status TEXT)""")
        self.q.execute("""CREATE TABLE outbox(
            id INTEGER PRIMARY KEY,external_id TEXT,status TEXT,msgid TEXT,
            request_hash TEXT,send_at_cst TEXT,to_addr TEXT,cc TEXT,
            last_attempt_at TEXT,retry_count INT,smtp_message_id TEXT,
            sent_at TEXT)""")
        self.c.execute("INSERT INTO tasks VALUES ('TASK-FICT-1','CUS-FICT-1','open')")
        self.c.execute("""INSERT INTO email_outbox VALUES(
            ?, 'CUS-FICT-1','TASK-FICT-1','scheduled','approved',
            'legacy_approver','2026-11-04 09:00:00',NULL,?,?,
            '2026-11-06 10:00:00','<fake-rfc-id>',?,'',
            NULL,NULL,NULL,NULL)""",(MAIL_ID,DIGEST,DIGEST,BUYER))
        self.add_physical(MAIL_ID)
        self.c.commit()
        os.chmod(self.phy,0o600)

    def add_physical(self,ext,status="pending",digest=DIGEST):
        self.q.execute("""INSERT INTO outbox(
            external_id,status,msgid,request_hash,send_at_cst,to_addr,
            cc,retry_count) VALUES(?,?,'<fake-rfc-id>',?,
            '2026-11-06 10:00:00',?,'',0)""",
            (ext,status,digest,BUYER))
        self.q.commit()

    def report(self):
        return M._summary(self.db,self.phy,actor=OWNER,
                          account=ACCOUNT,now_beijing=AT)

    def flags(self):
        return self.report()["classifications"]

    def test_exact_old_approval_stays_with_4192_and_discloses_nothing(self):
        before={p:p.stat().st_mtime_ns for p in (self.db,self.phy)}
        result=self.report()
        self.assertEqual(
            result["classifications"]["legacy_unbound_verified_correspondence"],1)
        self.assertEqual(result["classifications"]["legacy_new_approver_marker_absent"],1)
        self.assertEqual(result["classifications"]["time_future"],1)
        self.assertEqual(result["physical_state_counts"],{"pending":1})
        self.assertFalse(result["can_send"])
        self.assertFalse(result["can_migrate"])
        self.assertFalse(result["unverified_sent_replay_allowed"])
        self.assertEqual(result["new_4193_eligible_jobs"],0)
        self.assertEqual(result["smtp_messages_sent"],0)
        self.assertNotIn(BUYER,str(result))
        self.assertNotIn(MAIL_ID,str(result))
        self.assertEqual(before,{p:p.stat().st_mtime_ns for p in (self.db,self.phy)})

    def test_hash_change_cannot_be_replayed(self):
        self.q.execute("UPDATE outbox SET request_hash=?",( "b"*64,))
        self.q.commit()
        self.assertEqual(self.flags()["frozen_message_or_schedule_conflict"],1)

    def test_schedule_change_cannot_be_replayed(self):
        self.q.execute("UPDATE outbox SET send_at_cst='2026-11-08 09:00:00'")
        self.q.commit()
        self.assertEqual(self.flags()["frozen_message_or_schedule_conflict"],1)

    def test_wrong_recipient_or_rfc_message_id_fails_exact_correspondence(self):
        for field,value in (("to_addr","wrong@example.test"),
                            ("msgid","<mismatched>")):
            with self.subTest(field=field):
                self.q.execute("UPDATE outbox SET "+field+"=?",(value,))
                self.q.commit()
                expected=("rfc_message_id_not_unique_across_ledgers"
                          if field=="msgid" else "frozen_message_or_schedule_conflict")
                self.assertEqual(self.flags()[expected],1)
                self.q.execute("UPDATE outbox SET "+field+"=?",
                    (BUYER if field=="to_addr" else "<fake-rfc-id>",))
                self.q.commit()

    def test_legacy_missing_new_owner_fields_are_not_assigned_automatically(self):
        self.c.execute("UPDATE email_outbox SET mailbox_account_id=?",
                       (ACCOUNT,))
        self.c.commit()
        self.assertEqual(self.flags()["partial_ownership_binding_no_transfer"],1)
        self.c.execute("UPDATE email_outbox SET sales_owner_user_id=?",
                       (OWNER,))
        self.c.commit()
        self.assertEqual(
            self.flags()["account_bound_existing_4192_job_not_portable"],1)

    def test_wrong_owner_or_cross_mailbox_conflict(self):
        self.c.execute("UPDATE email_outbox SET sales_owner_user_id='usr_fake_iris'")
        self.c.commit()
        self.assertEqual(self.flags()["other_owner_or_mailbox_conflict"],1)
        self.c.execute("UPDATE email_outbox SET sales_owner_user_id=NULL, mailbox_account_id='mail_fake_iris'")
        self.c.commit()
        self.assertEqual(self.flags()["other_owner_or_mailbox_conflict"],1)

    def test_revoked_approval_is_not_a_schedulable_legacy_proof(self):
        self.c.execute("UPDATE email_outbox SET approval_status='revoked'")
        self.c.commit()
        self.assertEqual(self.flags()["approval_or_terminal_state_conflict"],1)

    def test_old_approver_and_time_are_required_for_legacy_correspondence(self):
        self.c.execute("UPDATE email_outbox SET approved_by=NULL")
        self.c.commit()
        self.assertEqual(self.flags()["old_approval_provenance_incomplete"],1)

    def test_closed_task_does_not_grant_reuse(self):
        self.c.execute("UPDATE tasks SET status='done'")
        self.c.commit()
        self.assertEqual(self.flags()["open_legacy_task_not_proven"],1)

    def test_duplicate_external_id_in_sent_history_never_replayed(self):
        self.add_physical(MAIL_ID,"sent")
        self.assertEqual(self.flags()["missing_or_duplicate_legacy_external_id"],1)

    def test_duplicate_rfc_mid_even_with_distinct_external_id_is_blocked(self):
        self.add_physical("EML-FICT-OTHER-SENT","sent")
        self.assertEqual(self.flags()["rfc_message_id_not_unique_across_ledgers"],1)

    def test_unknown_delivery_and_attempt_never_replayed(self):
        self.q.execute("UPDATE outbox SET status='delivery_unknown'")
        self.q.commit()
        self.assertEqual(self.flags()["nonpending_or_uncertain_legacy_state"],1)
        self.q.execute("UPDATE outbox SET status='pending',last_attempt_at='2026-11-04 11:00:00'")
        self.q.commit()
        self.assertEqual(self.flags()["legacy_prior_attempt_requires_reconciliation"],1)

    def test_missing_formal_record_is_safe(self):
        self.c.execute("DELETE FROM email_outbox")
        self.c.commit()
        self.assertEqual(self.flags()["formal_correspondence_missing_or_ambiguous"],1)

    def test_shadow_wrapper_adds_unproven_history_and_still_denies_send(self):
        statuses={
            "owner_user_id":OWNER,"account_id":ACCOUNT,
            "mailbox_id":SENDER,"existing_physical_port":4192,
            "physical_queue":{
                "in_flight_count":1,
                "terminal_status_counts":{"sent":8,"failed":0,"cancelled":0}},
            "historical_exact_reconciliation":{
                "ok":True,"exact_sent_evidence_count":4,
                "classifications":{
                    "sent_missing_formal_owner":3,
                    "sent_no_formal_crm_job":1}},
        }
        with patch.object(M.OUTBOUND,"inspect_readonly",return_value=statuses):
            result=M.inspect_readonly(self.db,self.db.parent,OWNER,ACCOUNT,
                queue_map={SENDER:(4192,self.phy)},now_beijing=AT)
        self.assertTrue(result["observations_stable"])
        self.assertEqual(result["physical_sent_unproven"],4)
        self.assertEqual(result["historical_sent_breakdown"]["missing_formal_owner"],3)
        self.assertEqual(result["historical_sent_breakdown"]["no_formal_crm_job"],1)
        self.assertEqual(result["historical_sent_breakdown"]["other_unproven"],0)
        self.assertEqual(result["pending_legacy_exception_count"],0)
        self.assertTrue(result["requires_manual_reconciliation"])
        self.assertFalse(result["can_migrate"])
        self.assertFalse(result["can_send"])
        self.assertEqual(result["queue_writes"],0)

    def test_wrapper_fails_wrong_owner_account_port_or_production_override(self):
        status={
            "owner_user_id":"usr_fake_other","account_id":ACCOUNT,
            "mailbox_id":SENDER,"existing_physical_port":4192,
        }
        with patch.object(M.OUTBOUND,"inspect_readonly",return_value=status):
            with self.assertRaises(M.LegacyQueueAuditError):
                M.inspect_readonly(self.db,self.db.parent,OWNER,ACCOUNT,
                    queue_map={SENDER:(4192,self.phy)},now_beijing=AT)
        status["owner_user_id"]=OWNER
        status["existing_physical_port"]=4193
        with patch.object(M.OUTBOUND,"inspect_readonly",return_value=status):
            with self.assertRaises(M.LegacyQueueAuditError):
                M.inspect_readonly(self.db,self.db.parent,OWNER,ACCOUNT,
                    queue_map={SENDER:(4192,self.phy)},now_beijing=AT)
        status["existing_physical_port"]=4192
        status["mailbox_id"]="alex@lanjingchemical.com"
        with patch.object(M.OUTBOUND,"inspect_readonly",return_value=status):
            with self.assertRaises(M.LegacyQueueAuditError):
                M.inspect_readonly(self.db,self.db.parent,OWNER,ACCOUNT,
                    queue_map={"alex@lanjingchemical.com":(4192,self.phy)},
                    now_beijing=AT)

    def test_symlink_and_actual_cutover_are_rejected(self):
        link=self.phy.parent/"symlink.sqlite"
        link.symlink_to(self.phy)
        with self.assertRaises(M.LegacyQueueAuditError):
            M._summary(self.db,link,actor=OWNER,account=ACCOUNT,now_beijing=AT)
        with self.assertRaises(M.LegacyQueueAuditError):
            M.no_live_cutover(self.db)


if __name__=="__main__":
    unittest.main()
