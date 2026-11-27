"""Offline synthetic checks: no customer lookups, no SMTP, no live Provider."""
from __future__ import annotations

import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import first_touch_evidence_brief as BRIEF
import lanjing_grade_redraft_recovery as RECOVERY


class InvalidGradeRedraftTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.cid="CUS-SYNTH-GRADE"
        self.old="EML-SYNTH-OLD"
        self.contact="CON-SYNTH-GRADE"
        self.task="TSK-SYNTH-GRADE"
        self.conn.execute("""INSERT INTO customers
           (id,name,domain,country,source_primary,status,excluded,owner_user_id)
           VALUES(?, 'Fictional Plastics', 'fictional-plastics.com',
                  'Uganda','Customer Intake','待开发',0,'usr_alex')""",(self.cid,))
        self.conn.execute("""INSERT INTO crm_customer_intake
          (id,owner_user_id,source,request_key,status,customer_id,created_at,updated_at)
          VALUES('INT-SYNTH-GRADE','usr_alex','manual','synthetic-grade-request',
                 'created_hold',?, '2026-11-10','2026-11-10')""",(self.cid,))
        self.conn.execute("""INSERT INTO contacts
          (id,customer_id,email,source,verify_result,email_mx,verified_at)
          VALUES(?,?,'admin@fictional-plastics.com',
                 'Agent官网研究:https://fictional-plastics.com/contact',
                 '通过',1,'2026-11-10')""",(self.contact,self.cid))
        self.conn.execute("""INSERT INTO tasks
          (id,customer_id,status,task_type,processing_state)
          VALUES(?,?,'open','first_touch','awaiting_email_approval')""",
          (self.task,self.cid))
        self.conn.execute("""INSERT INTO email_outbox
          (id,customer_id,contact_id,task_id,to_addr,subject,body_text,
           ai_provider,ai_prompt_version,ai_metadata_json,status,approval_status,
           sales_owner_user_id,mailbox_account_id,created_at,updated_at)
          VALUES (?,?,?,?,?,'3988 nucleating agent supply',
          'We offer 3988 for your plastics business.','codex',
          'lanjing-intake-timeboxed-first-touch-v1',?,
          'awaiting_approval','awaiting_approval',
          'usr_alex','mail_alex_lanjing','2026-11-10','2026-11-10')""",
          (self.old,self.cid,self.contact,self.task,
           "admin@fictional-plastics.com",json.dumps({
               "trial_inquiry_only":True,
               "grounded_copy_evidence":{
                   "official_application_terms":["plastics"],
                   "seller_offer_candidates":["3988"]}})))
        self.conn.execute("""INSERT INTO crm_intake_trial_jobs
           (customer_id,stage,outbox_id,contact_id,next_attempt_at,updated_at)
           VALUES (?,'awaiting_approval',?,?,'2026-11-10','2026-11-10')""",
           (self.cid,self.old,self.contact))
        self.conn.commit()
        self.source_patch=patch.dict(RECOVERY.REQUESTED_SOURCES,
                                    {self.old:self.cid},clear=True)
        self.sender_patch=patch.object(RECOVERY.IDENTITY,"ai_sender_context",
                            return_value={"user_id":"usr_alex",
                                          "mailbox_account_id":"mail_alex_lanjing"})
        self.source_patch.start()
        self.sender_patch.start()

    def tearDown(self):
        self.sender_patch.stop()
        self.source_patch.stop()
        self.conn.close()

    def test_reconcile_claims_once_without_cancelling_old(self):
        self.assertTrue(RECOVERY.eligible(self.conn,self.old))
        result=RECOVERY.reconcile(self.conn)
        self.assertEqual(result["requeued"],[self.old])
        self.conn.commit()
        self.assertFalse(RECOVERY.eligible(self.conn,self.old))
        self.assertTrue(RECOVERY.eligible(self.conn,self.old,requeued=True))
        self.assertEqual(RECOVERY.source_for_job(self.conn,self.cid),self.old)
        self.assertEqual(RECOVERY.reconcile(self.conn)["requeued"],[])
        old=self.conn.execute("SELECT status,approval_status,sent_at FROM email_outbox WHERE id=?",
                              (self.old,)).fetchone()
        self.assertEqual((old["status"],old["approval_status"],old["sent_at"]),
                         ("awaiting_approval","awaiting_approval",None))

    def test_cancellation_is_reverted_with_new_draft_failure(self):
        RECOVERY.reconcile(self.conn)
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        tid=RECOVERY.cancel_source_in_transaction(self.conn,self.cid,self.old)
        self.assertEqual(tid,self.task)
        self.assertEqual(self.conn.execute("SELECT status FROM email_outbox WHERE id=?",
                                          (self.old,)).fetchone()[0],"cancelled")
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT status FROM email_outbox WHERE id=?",
                                          (self.old,)).fetchone()[0],"awaiting_approval")

    def test_foreign_or_approved_or_sent_source_never_requeues(self):
        self.assertFalse(RECOVERY.eligible(self.conn,"EML-UNKNOWN"))
        self.conn.execute("UPDATE email_outbox SET approved_at='2026-11-10' WHERE id=?",
                          (self.old,))
        self.assertFalse(RECOVERY.eligible(self.conn,self.old))
        self.conn.execute("UPDATE email_outbox SET approved_at=NULL,sent_at='2026-11-10' WHERE id=?",
                          (self.old,))
        self.assertFalse(RECOVERY.eligible(self.conn,self.old))
        self.conn.execute("UPDATE email_outbox SET sent_at=NULL WHERE id=?",(self.old,))
        self.conn.execute("INSERT INTO email_outbox(id,customer_id,status) "
                          "VALUES('EML-DUPLICATE',?,'awaiting_approval')",(self.cid,))
        self.assertFalse(RECOVERY.eligible(self.conn,self.old))

    def test_no_specific_material_does_not_advertise_a_grade(self):
        self.assertFalse(BRIEF._grade_supported_for_terms("AO-1010",["masterbatch"]))
        self.assertEqual(BRIEF.select_intro_offer_options([
            {"code":"AO-1010","application_terms":["masterbatch"]},
            {"code":"AO-168","application_terms":["masterbatch"]}],
            ["masterbatch"]),[])
        self.assertTrue(BRIEF._grade_supported_for_terms("AO-1010",["polyethylene"]))

    def test_full_worker_creates_new_review_only_after_atomic_old_cancel(self):
        import tempfile
        from pathlib import Path
        import lanjing_intake_trial_service as TRIAL
        with tempfile.TemporaryDirectory() as folder:
            path=str(Path(folder)/"synthetic.sqlite")
            with db.get_conn(path) as dst:
                self.conn.backup(dst)
            history={"restrictions":[],"contacts":[],"historical_only":{},"evidence":[]}
            provider={"callable":True,"mode":"codex","effective_model":"mock"}
            def fake_create(conn,customer,contact,tid,candidate,state,draft,**kw):
                status=conn.execute("SELECT status FROM email_outbox WHERE id=?",
                                    (self.old,)).fetchone()[0]
                self.assertEqual(status,"cancelled")
                self.assertEqual(draft["metadata"][
                    "owner_requested_grade_fit_recovery_source"],self.old)
                conn.execute("""INSERT INTO email_outbox
                    (id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                     status,approval_status,content_hash,ai_provider,ai_metadata_json,
                     created_at,updated_at)
                    VALUES('EML-SYNTH-NEW',?,?,?,?,?,?,
                           'awaiting_approval','awaiting_approval','TEST_HASH',
                           'codex',?, ?,?)""",
                    (customer["id"],contact["id"],tid,contact["email"],
                     draft["subject"],draft["body"],
                     json.dumps({"trial_inquiry_only":True,
                                 "grounded_copy_evidence":{
                                     "seller_offer_candidates":[],
                                     "official_application_terms":[]}}),
                     db.now_str(),db.now_str()))
                return {"created":True,"outbox_id":"EML-SYNTH-NEW"}
            with (patch.object(TRIAL,"get_conn",lambda:db.get_conn(path)),
                  patch("company_runtime_scope.active_company",return_value="LANJING"),
                  patch.object(TRIAL.PROGRESS,"project",return_value={
                     "stages":[{"done":True}]*3}),
                  patch.object(TRIAL.FIRST,"_facts",return_value=({},history)),
                  patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]),
                  patch("lanjing_historical_referral_intelligence."
                        "relationship_first_touch_block",return_value=False),
                  patch.object(TRIAL.REFERRAL,"provider_history_pack",
                     return_value={"explicit_customer_referral":{"known":False}}),
                  patch.object(TRIAL.AIP,"provider_status",return_value=provider),
                  patch.object(TRIAL.COPY,"_ai_first_touch_copy",
                     return_value=("Polymer additive supplier introduction",
                      "We supply stabilizer families for plastic processing. "
                      "Could you refer your purchasing team? Best regards,",
                      "ai_provider")) as ai,
                  patch.object(TRIAL.AWS,"_create_email_draft",side_effect=fake_create),
                  patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),
                  patch.object(TRIAL.EOS,"outbound_closing_errors",return_value=[]),
                  patch.object(TRIAL.EOS,"compute_content_hash",return_value="TEST_HASH")):
                result=TRIAL.run_once()
            self.assertEqual(result["action"],"draft_waiting_approval",result)
            ai.assert_called_once()
            with db.get_conn(path) as conn:
                old=conn.execute("SELECT status,approval_status FROM email_outbox "
                                 "WHERE id=?",(self.old,)).fetchone()
                new=conn.execute("SELECT status,approval_status,approved_at,sent_at "
                                 "FROM email_outbox WHERE id='EML-SYNTH-NEW'").fetchone()
                job=conn.execute("SELECT stage,outbox_id FROM crm_intake_trial_jobs "
                                 "WHERE customer_id=?",(self.cid,)).fetchone()
                task=conn.execute("SELECT status FROM tasks WHERE id=?",
                                  (self.task,)).fetchone()
                self.assertEqual(tuple(old),("cancelled","revoked"))
                self.assertEqual(tuple(new),("awaiting_approval","awaiting_approval",
                                             None,None))
                self.assertEqual(tuple(job),("awaiting_approval","EML-SYNTH-NEW"))
                self.assertEqual(task[0],"done")

if __name__=="__main__":
    unittest.main()
