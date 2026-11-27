"""Synthetic, offline test of 4193 no-SMTP -> NEW AI first-touch approval.

Uses temporary CRM and isolated synthetic 4193 ledger, never production
queue/credentials or a live Provider/SMTP invocation.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import lanjing_intake_trial_service as TRIAL
import lanjing_preflight_redraft_recovery as RECOVERY
import lanjing_initial_outreach_service as FIRST
import multi_sales_mail_hub_m658 as HUB
import services as SV
from test_lanjing_intake_trial import TimeboxedFirstTouchTests


class VerifiedPreflightFirstTouchRecoveryTests(unittest.TestCase):
    OLD_ID="EML-SYN-PREFLIGHT"
    TASK_ID="TSK-SYN-PREFLIGHT"
    MSGID="<synthetic-4193-preflight@lanjingchemical.com>"
    WHEN=dt.datetime(2026,11,10,20,40,0)

    def setUp(self):
        self.fixture=TimeboxedFirstTouchTests(
            "test_general_official_address_can_prepare_review_draft_without_sku_or_named_person")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.prepare_research()
        self.customer_id=self.fixture.customer_id
        self.temp=tempfile.TemporaryDirectory(prefix="fake-4193-no-smtp-")
        self.addCleanup(self.temp.cleanup)
        self.runtime=Path(self.temp.name)
        self.sender="alex@lanjingchemical.com"
        self.account="mail_alex_lanjing"
        slot=HUB._slot(self.account,self.sender)
        path=self.runtime/"mail_hub_4193"/slot/"isolated_outbox.sqlite3"
        path.parent.mkdir(parents=True)
        self.queue=sqlite3.connect(path)
        self.addCleanup(self.queue.close)
        self.queue.execute("""CREATE TABLE outbox(
            external_id TEXT PRIMARY KEY,mailbox_account_id TEXT,
            owner_user_id TEXT,sender TEXT,status TEXT,
            smtp_status TEXT,error TEXT,attempt_count INTEGER,
            sent_at TEXT,smtp_message_id TEXT,msgid TEXT,to_addr TEXT)""")
        self.queue.execute(
            """INSERT INTO outbox VALUES(?,?,?,?,
               'delivery_unknown','preflight_refused',
               'presend:recipient_hours',1,NULL,?,?,?)""",
            (self.OLD_ID,self.account,"usr_alex",self.sender,
             self.MSGID,self.MSGID,"info@synthetic-film-polymer.com"),
        )
        self.queue.commit()
        with self.fixture.db() as c:
            c.execute("""UPDATE customers SET status='待开发',excluded=0,
                exclude_reason=NULL WHERE id=?""",(self.customer_id,))
            contact=c.execute("SELECT * FROM contacts WHERE customer_id=?",
                              (self.customer_id,)).fetchone()
            self.contact_id=contact["id"]
            c.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                is_do_not_send=0,verified_at=? WHERE id=?""",
                (db.now_str(),self.contact_id))
            c.execute("""INSERT INTO tasks(
                id,customer_id,action,due_date,kind,priority,status,is_send,
                task_type,processing_state,requires_approval,note,
                created_at,updated_at)
                VALUES(?,?,'Review original first touch','2026-11-10',
                       'waiting','B','open',0,'first_touch',
                       'awaiting_scheduled_send',1,'Synthetic original',
                       '2026-11-10 10:00','2026-11-10 17:00')""",
                (self.TASK_ID,self.customer_id))
            c.execute("""INSERT INTO email_outbox(
                id,customer_id,contact_id,task_id,
                to_addr,status,approval_status,subject,body_text,
                ai_provider,ai_prompt_version,
                sales_owner_user_id,mailbox_account_id,email_mcp_msgid,
                approved_content_hash,smtp_status,delivery_status,
                send_at_beijing,created_at,updated_at)
                VALUES(?,?,?,?,?,'failed','approved',
                       'Antioxidant supply to synthetic film factory',
                       'Original synthetic unsent approval','codex',?,
                       'usr_alex',?,?,'SYNTHETIC_HASH',
                       'preflight_refused','blocked_before_smtp',
                       '2026-11-10 17:00',
                       '2026-11-10 15:20','2026-11-10 17:00:15')""",
                (self.OLD_ID,self.customer_id,self.contact_id,self.TASK_ID,
                 contact["email"],RECOVERY.OLD_PROMPT,self.account,self.MSGID))
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                customer_id,stage,attempts,next_attempt_at,
                last_error,contact_id,outbox_id,updated_at)
                VALUES(?,'awaiting_approval',3,'2026-11-10 15:36',
                       '',?,?, '2026-11-10 17:00:20')""",
                (self.customer_id,self.contact_id,self.OLD_ID))
            SV.log_change(
                c,"email_outbox",self.OLD_ID,"status","scheduled","failed",
                reason="Signed 4193 physical preflight stopped before SMTP",
                actor="4193_signed_terminal_result_reconciler",
                evidence={"remote_signed":True,
                          "preflight_refused_no_smtp":True,
                          "remote_smtp_status":"preflight_refused",
                          "remote_msgid":self.MSGID,
                          "approved_hash":"SYNTHETIC_HASH"})
            c.commit()

    def project(self,*,dry_run=False):
        with (self.fixture.db() as c,
              patch.object(RECOVERY.IDENTITY,"ai_sender_context",
                           return_value={"user_id":"usr_alex",
                               "mailbox_account_id":self.account,
                               "sender_email":self.sender})):
            return RECOVERY.reconcile(
                c,now=self.WHEN,runtime_root=self.runtime,dry_run=dry_run)

    def test_signed_separate_physical_queue_preview_is_strict_and_readonly(self):
        before=None
        with self.fixture.db() as c:
            before=dict(c.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",
                                  (self.customer_id,)).fetchone())
        self.assertEqual(self.project(dry_run=True)["eligible"],[self.OLD_ID])
        with self.fixture.db() as c:
            after=dict(c.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",
                                 (self.customer_id,)).fetchone())
        self.assertEqual(before,after)
        self.assertEqual(self.project(dry_run=False)["requeued"],[self.OLD_ID])
        self.assertEqual(self.project(dry_run=False)["requeued"],[])
        with self.fixture.db() as c:
            r=c.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",
                        (self.customer_id,)).fetchone()
            self.assertEqual(r["stage"],"preflight_redraft")
            self.assertIsNone(r["outbox_id"])
            original=c.execute("SELECT status,approval_status,sent_at FROM email_outbox WHERE id=?",
                               (self.OLD_ID,)).fetchone()
            self.assertEqual(tuple(original),("failed","approved",None))
            self.assertEqual(c.execute("SELECT count(*) FROM change_log WHERE field=?",
                                       (RECOVERY.AUDIT_FIELD,)).fetchone()[0],1)

    def test_unsafe_or_unproven_dispatch_does_not_resume(self):
        checks=(
            ("bad_smtp_result","UPDATE outbox SET smtp_status='accepted'"),
            ("lost_signed_queue_record","DELETE FROM outbox"),
            ("real_physical_submission","UPDATE outbox SET sent_at='2026-11-10 17:00:20'"),
            ("ambiguous_result","UPDATE outbox SET error='smtp_result_ambiguous'"),
        )
        for name,stmt in checks:
            with self.subTest(name=name):
                # Independent 4193 worker opens its own read-only connection:
                # commit the altered receipt before asserting it is rejected.
                self.queue.execute(stmt)
                self.queue.commit()
                self.assertEqual(self.project(dry_run=True)["eligible"],[])
                self.queue.execute("DELETE FROM outbox")
                self.queue.execute(
                    """INSERT INTO outbox VALUES(?,?,?,?,
                       'delivery_unknown','preflight_refused',
                       'presend:recipient_hours',1,NULL,?,?,?)""",
                    (self.OLD_ID,self.account,"usr_alex",self.sender,
                     self.MSGID,self.MSGID,
                     "info@synthetic-film-polymer.com"))
                self.queue.commit()
        with self.fixture.db() as c:
            c.execute("UPDATE email_outbox SET delivery_status='delivery_unconfirmed' WHERE id=?",
                      (self.OLD_ID,))
            c.commit()
        self.assertEqual(self.project(dry_run=True)["eligible"],[])

    def test_new_approval_uses_ai_worker_and_never_resends_source(self):
        self.project(dry_run=False)
        synthetic_history={"restrictions":[],"historical_only":{},
                           "contacts":[],"evidence":[]}
        fake_provider={"callable":True,"mode":"codex","effective_model":"synthetic-mock"}
        observed=[]
        def fake_provider_copy(conn,customer,contact,*,warm_context=None,**kwargs):
            self.assertTrue(warm_context["preflight_redraft_after_verified_no_smtp"])
            self.assertEqual(contact["id"],self.contact_id)
            observed.append("provider")
            return ("Fresh supplier antioxidant offer for film processing",
                    "Hello purchasing, we supply antioxidants for polymer applications. "
                    "Could you advise whether our range is relevant? Best regards,",
                    "ai_provider")
        def fake_create(conn,customer,contact,task_id,candidate_id,state,draft,**kwargs):
            self.assertNotEqual(task_id,self.TASK_ID)
            self.assertEqual(draft["metadata"]["human_approval_required"],True)
            self.assertEqual(draft["metadata"]["copy_origin"],"ai_provider")
            self.assertEqual(draft["prompt_version"],TRIAL.VERSION)
            self.assertEqual(draft["subject"].startswith("Re:"),False)
            self.assertEqual(contact["email"],"info@synthetic-film-polymer.com")
            conn.execute("""INSERT INTO email_outbox(
                id,customer_id,contact_id,task_id,to_addr,
                subject,body_text,status,approval_status,content_hash,
                created_at,updated_at)
                VALUES('EML-SYN-NEW',?,?,?,?,?,?,
                       'awaiting_approval','awaiting_approval','TEST_HASH',?,?)""",
                (customer["id"],contact["id"],task_id,contact["email"],
                 draft["subject"],draft["body"],db.now_str(),db.now_str()))
            return {"created":True,"outbox_id":"EML-SYN-NEW"}

        with (patch.object(TRIAL.FIRST,"_facts",return_value=({},synthetic_history)),
              patch.object(TRIAL.REFERRAL,"provider_history_pack",
                           return_value={"explicit_customer_referral":{"known":False}}),
              patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]),
              patch.object(TRIAL.AIP,"provider_status",return_value=fake_provider),
              patch.object(TRIAL.COPY,"_ai_first_touch_copy",
                           side_effect=fake_provider_copy),
              patch.object(TRIAL.AWS,"_create_email_draft",side_effect=fake_create),
              patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),
              patch.object(TRIAL.EOS,"outbound_closing_errors",return_value=[]),
              patch.object(TRIAL.EOS,"compute_content_hash",return_value="TEST_HASH"),
              patch.object(RECOVERY,"reconcile",return_value={"eligible":[],"requeued":[]})):
            result=TRIAL.run_once()
        self.assertEqual(result["action"],"draft_waiting_approval",result)
        self.assertEqual(observed,["provider"])
        with self.fixture.db() as c:
            rows=c.execute("SELECT id,status,approval_status,sent_at FROM email_outbox ORDER BY id").fetchall()
            self.assertEqual([r["id"] for r in rows],["EML-SYN-NEW",self.OLD_ID])
            self.assertEqual(c.execute("SELECT status FROM tasks WHERE id=?",
                                       (self.TASK_ID,)).fetchone()[0],"done")
            trial=c.execute("SELECT stage,outbox_id FROM crm_intake_trial_jobs WHERE customer_id=?",
                            (self.customer_id,)).fetchone()
            self.assertEqual(tuple(trial),("awaiting_approval","EML-SYN-NEW"))
            self.assertIsNone(c.execute("SELECT sent_at FROM email_outbox WHERE id='EML-SYN-NEW'").fetchone()[0])
    def test_owner_requested_six_only_capped_review_slot(self):
        self.project(dry_run=False)
        with self.fixture.db() as c:
            c.execute("""INSERT INTO tasks(
                id,customer_id,action,due_date,kind,priority,status,is_send,
                task_type,processing_state,requires_approval,note,
                created_at,updated_at)
                VALUES('TSK-NEW-REVIEW',?,'Synthetic regenerated review',
                       '2026-11-10','waiting','B','open',0,'first_touch',
                       'awaiting_email_approval',1,'Never automatically sent',
                       '2026-11-10','2026-11-10')""",(self.customer_id,))
            c.commit()
            with patch.object(RECOVERY,"OWNER_REQUESTED_20261110",
                              frozenset((self.OLD_ID,))):
                allowed=RECOVERY.owner_requested_review_slot(
                    c,self.customer_id,'TSK-NEW-REVIEW',self.OLD_ID,
                    runtime_root=self.runtime,now=self.WHEN)
                self.assertTrue(allowed)
                self.assertFalse(RECOVERY.owner_requested_review_slot(
                    c,self.customer_id,self.TASK_ID,self.OLD_ID,
                    runtime_root=self.runtime,now=self.WHEN))
                self.assertFalse(RECOVERY.owner_requested_review_slot(
                    c,self.customer_id,'TSK-NEW-REVIEW','EML-OTHER',
                    runtime_root=self.runtime,now=self.WHEN))
                self.assertFalse(RECOVERY.owner_requested_review_slot(
                    c,self.customer_id,'TSK-NEW-REVIEW',self.OLD_ID,
                    runtime_root=self.runtime,now=dt.datetime(2026,11,13)))
                c.execute("""INSERT INTO email_outbox(
                    id,customer_id,status,approval_status,subject,created_at)
                    VALUES('EML-SYN-CONCURRENT',?,'awaiting_approval',
                           'awaiting_approval','Synthetic held','2026-11-10')""",
                    (self.customer_id,))
                self.assertFalse(RECOVERY.owner_requested_review_slot(
                    c,self.customer_id,'TSK-NEW-REVIEW',self.OLD_ID,
                    runtime_root=self.runtime,now=self.WHEN))

    def test_cap_exception_creates_only_new_unapproved_ai_review(self):
        import agent_work_service as AWS
        self.project(dry_run=False)
        with self.fixture.db() as c:
            c.execute("""INSERT INTO tasks(
                id,customer_id,action,due_date,kind,priority,status,is_send,
                task_type,processing_state,requires_approval,note,
                created_at,updated_at)
                VALUES('TSK-NEW-REVIEW',?,'Synthetic regenerated review',
                       '2026-11-10','waiting','B','open',0,'first_touch',
                       'awaiting_email_approval',1,'No sending',
                       '2026-11-10','2026-11-10')""",(self.customer_id,))
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(self.customer_id,)).fetchone())
            contact=dict(c.execute(
                "SELECT * FROM contacts WHERE id=?",(self.contact_id,)).fetchone())
            draft={"subject":"Antioxidant supply for synthetic film applications",
                   "body":"Synthetic AI-authored supplier offer with buyer-referral question.",
                   "provider":{"mode":"codex","model":"synthetic-only"},
                   "prompt_version":TRIAL.VERSION,
                   "metadata":{"copy_origin":"ai_provider",
                               "human_approval_required":True,
                               "owner_requested_preflight_recovery_source":self.OLD_ID}}
            with (patch.object(RECOVERY,"OWNER_REQUESTED_20261110",
                               frozenset((self.OLD_ID,))),
                  patch.object(RECOVERY,"_physical_no_smtp",return_value=True),
                  patch.object(AWS.ABS,"check",return_value={
                      "allowed":False,"block_reason":"email_pending_approval_cap"}),
                  patch.object(AWS.CLS,"automatic_outreach_guard",
                               return_value={"allowed":True}),
                  patch.object(AWS,"_safe_send_time",return_value={
                      "send_at_beijing":"2026-11-11 17:00"}),
                  patch("multi_sales_email_policy.native_employee_drafts_enabled",
                        return_value=False),
                  patch("multi_sales_email_policy.freeze_new_draft",
                        return_value={})):
                result=AWS._create_email_draft(
                    c,customer,contact,'TSK-NEW-REVIEW',self.contact_id,
                    'not_contacted',draft,actor="lanjing_intake_trial_worker")
            self.assertTrue(result["created"],result)
            row=c.execute("SELECT * FROM email_outbox WHERE id=?",
                          (result["outbox_id"],)).fetchone()
            self.assertEqual(row["status"],"awaiting_approval")
            self.assertEqual(row["approval_status"],"awaiting_approval")
            self.assertIsNone(row["approved_at"])
            self.assertIsNone(row["scheduled_at"])
            self.assertIsNone(row["sent_at"])
            self.assertIsNone(row["smtp_message_id"])
            self.assertEqual(row["ai_provider"],"codex")
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log WHERE entity='email_outbox'
                   AND entity_id=? AND field=
                   'owner_requested_preflight_review_cap_exception'""",
                (result["outbox_id"],)).fetchone()[0],1)
            # Same task or new task cannot consume a second exception,
            # because another active pending review now exists.
            self.assertFalse(RECOVERY.owner_requested_review_slot(
                c,self.customer_id,"TSK-NEW-REVIEW",self.OLD_ID,
                runtime_root=self.runtime,now=self.WHEN))


if __name__=="__main__":
    unittest.main()
