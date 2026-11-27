"""Offline synthetic in-place initial-outreach revision; NEVER real customer writes."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import email_outbox_service as EOS
import lanjing_inplace_grade_recovery as I


class InplaceGradeRefreshTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.cid="CUS-SYNTH-INPLACE"
        self.eid="EML-SYNTH-INPLACE"
        self.tid="TSK-SYNTH-INPLACE"
        self.conid="CON-SYNTH-INPLACE"
        self.c.execute("""INSERT INTO customers
          (id,name,domain,country,source_primary,status,excluded,owner_user_id)
          VALUES(?,'Fictional Plastics','fictional.com','Oman',
                 'Customer Intake','待开发',0,'usr_alex')""",(self.cid,))
        self.c.execute("""INSERT INTO crm_customer_intake
          (id,owner_user_id,source,request_key,status,customer_id,
           created_at,updated_at)
          VALUES('INT-SYNTH-INPLACE','usr_alex','manual','synthetic-inplace',
                 'created_hold',?,'2026-11-10','2026-11-10')""",(self.cid,))
        self.c.execute("""INSERT INTO contacts
          (id,customer_id,email,role_class,source,verify_result,email_mx)
          VALUES(?,?,'sales@fictional.com','销售',
                 'Agent官网研究:https://fictional.com/products','通过',1)""",
                 (self.conid,self.cid))
        self.c.execute(
            "UPDATE contacts SET verified_at='2026-11-10',is_do_not_send=0 "
            "WHERE id=?",(self.conid,))
        self.c.execute("""INSERT INTO tasks
          (id,customer_id,status,task_type,processing_state)
          VALUES(?,?,'open','first_touch','awaiting_email_approval')""",
          (self.tid,self.cid))
        meta=json.dumps({"trial_inquiry_only":True,
              "grounded_copy_evidence":{"official_application_terms":["PVC"],
                                         "seller_offer_candidates":["UV-P"]}})
        self.c.execute("""INSERT INTO email_outbox
          (id,customer_id,contact_id,task_id,to_addr,subject,body_text,
           body_html,attachments_json,ai_provider,ai_prompt_version,
           ai_metadata_json,status,approval_status,
           sales_owner_user_id,mailbox_account_id,created_at,updated_at)
          VALUES(?,?,?,?,?,'UV-P for PVC conduits','We offer UV-9999.',
                 '<p>We offer UV-9999.</p>','[]','codex',
                 'lanjing-intake-timeboxed-first-touch-v1',?,
                 'awaiting_approval','awaiting_approval','usr_alex',
                 'mail_alex_lanjing','2026-11-10','2026-11-10')""",
                 (self.eid,self.cid,self.conid,self.tid,
                  "sales@fictional.com",meta))
        prev=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                 (self.eid,)).fetchone())
        h=EOS.compute_content_hash(prev)
        self.c.execute("UPDATE email_outbox SET content_hash=? WHERE id=?",
                       (h,self.eid))
        self.old_hash=h
        self.c.execute("""INSERT INTO crm_intake_trial_jobs
          (customer_id,stage,outbox_id,contact_id,next_attempt_at,updated_at)
          VALUES(?,'awaiting_approval',?,?,'2026-11-10','2026-11-10')""",
          (self.cid,self.eid,self.conid))
        self.c.commit()
        self.patches=[
           patch.object(I,"SOURCE_ID",self.eid),
           patch.object(I,"CUSTOMER_ID",self.cid),
           patch.object(I.IDENTITY,"ai_sender_context",return_value={
               "user_id":"usr_alex","mailbox_account_id":"mail_alex_lanjing"})]
        for x in self.patches:x.start()

    def tearDown(self):
        for x in reversed(self.patches):x.stop()
        self.c.close()

    def fresh(self):
        return {"subject":"Polymer UV stabilization for PVC conduits",
            "body_text":"We offer UV absorber families for potential outdoor "
              "PVC conduit applications. Could you connect us with purchasing?",
            "body_html":"<p>We offer UV absorber families for potential "
              "outdoor PVC conduit applications.</p>",
            "attachments_json":"[]",
            "send_at_beijing":"2026-11-12 13:00",
            "ai_provider":"codex","ai_model":"synthetic",
            "ai_prompt_version":"lanjing-intake-timeboxed-first-touch-v1",
            "ai_context_hash":"new-synthetic",
            "ai_metadata_json":json.dumps({
              "trial_inquiry_only":True,"inplace_quality_source":self.eid,
              "grounded_copy_evidence":{
                 "evidence_confidence_policy":
                   "first_touch_grade_evidence_confidence_v2",
                 "seller_offer_candidates":[],
                 "official_application_terms":["PVC"]}})}

    def test_claim_once_and_preserve_review_without_new_number(self):
        self.assertTrue(I.eligible(self.c))
        self.assertTrue(I.reconcile(self.c)["claimed"])
        self.c.commit()
        self.assertFalse(I.eligible(self.c))
        self.assertTrue(I.eligible(self.c,claimed=True))
        self.assertFalse(I.reconcile(self.c)["claimed"])
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox"
                                       ).fetchone()[0],1)

    def test_atomic_overwrite_retains_original_content_in_audit(self):
        I.reconcile(self.c)
        self.c.commit()
        self.c.execute("BEGIN IMMEDIATE")
        before=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                   (self.eid,)).fetchone())
        new=I.audit_and_replace(self.c,before,self.fresh(),validation=[])
        self.c.commit()
        now=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.eid,)).fetchone())
        self.assertEqual(now["id"],self.eid)
        self.assertNotEqual(now["content_hash"],self.old_hash)
        self.assertEqual(now["content_hash"],new)
        self.assertEqual(EOS.compute_content_hash(now),new)
        self.assertEqual(now["status"],"awaiting_approval")
        self.assertEqual(now["approval_status"],"awaiting_approval")
        self.assertIsNone(now["approved_at"])
        self.assertIsNone(now["sent_at"])
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox"
                                       ).fetchone()[0],1)
        event=self.c.execute("""SELECT old_value FROM change_log
           WHERE entity='email_outbox' AND entity_id=? AND
           field='owner_requested_ai_inplace_review_rewrite'""",
           (self.eid,)).fetchone()
        self.assertIn("We offer UV-9999.",json.loads(event[0])["body_text"])
        self.assertFalse(I.eligible(self.c,claimed=True))

    def test_second_owner_natural_revision_is_one_time_and_audits_every_version(self):
        self.assertTrue(I.reconcile(self.c)["claimed"])
        self.c.commit()
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.eid,)).fetchone())
        self.c.execute("BEGIN IMMEDIATE")
        first_hash=I.audit_and_replace(self.c,old,self.fresh(),validation=[])
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='awaiting_approval' "
                       "WHERE customer_id=?",(self.cid,))
        self.c.commit()
        with patch.object(I,"NATURAL_SOURCE_HASH",first_hash):
            self.assertFalse(I.eligible(self.c))
            self.assertTrue(I.eligible(self.c,revision="natural"))
            self.assertTrue(I.reconcile(self.c,revision="natural")["claimed"])
            self.c.commit()
            self.assertTrue(I.eligible(self.c,claimed=True,revision="natural"))
            newer=self.fresh()
            newer["subject"]="Polymer additives — purchasing contact"
            newer["body_text"]=(
                "We supply additives for PVC conduits where relevant. "
                "Please forward this email to purchasing or share their address.")
            meta=json.loads(newer["ai_metadata_json"])
            meta["inplace_natural_quality_revision"]="owner_requested_second_inplace_natural_rewrite"
            newer["ai_metadata_json"]=json.dumps(meta)
            before=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                      (self.eid,)).fetchone())
            self.c.execute("BEGIN IMMEDIATE")
            second_hash=I.audit_and_replace(
                self.c,before,newer,validation=[],revision="natural")
            self.c.execute("UPDATE crm_intake_trial_jobs SET stage='awaiting_approval' "
                           "WHERE customer_id=?",(self.cid,))
            self.c.commit()
            rows=self.c.execute("SELECT old_value FROM change_log WHERE "
                "entity='email_outbox' AND entity_id=? AND "
                "field='owner_requested_ai_inplace_review_rewrite' ORDER BY id",
                (self.eid,)).fetchall()
            self.assertEqual(len(rows),2)
            self.assertEqual(json.loads(rows[0][0])["content_hash"],self.old_hash)
            self.assertEqual(json.loads(rows[1][0])["content_hash"],first_hash)
            latest=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                       (self.eid,)).fetchone())
            self.assertEqual(latest["content_hash"],second_hash)
            self.assertEqual(EOS.compute_content_hash(latest),second_hash)
            self.assertEqual(latest["status"],"awaiting_approval")
            self.assertEqual(latest["approval_status"],"awaiting_approval")
            self.assertIsNone(latest["approved_at"])
            self.assertIsNone(latest["sent_at"])
            self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox"
                                            ).fetchone()[0],1)
            self.assertFalse(I.eligible(self.c,revision="natural"))
            self.assertFalse(I.reconcile(self.c,revision="natural")["claimed"])

    def test_second_natural_revision_refuses_stale_hash_or_approval(self):
        self.assertTrue(I.reconcile(self.c)["claimed"])
        self.c.commit()
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.eid,)).fetchone())
        self.c.execute("BEGIN IMMEDIATE")
        first_hash=I.audit_and_replace(self.c,old,self.fresh(),validation=[])
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='awaiting_approval' "
                       "WHERE customer_id=?",(self.cid,))
        self.c.commit()
        self.assertFalse(I.eligible(self.c,revision="natural"))
        with patch.object(I,"NATURAL_SOURCE_HASH",first_hash):
            self.assertTrue(I.eligible(self.c,revision="natural"))
            self.c.execute("UPDATE email_outbox SET approved_at='2026-11-11' "
                           "WHERE id=?",(self.eid,))
            self.assertFalse(I.eligible(self.c,revision="natural"))
            self.c.execute("UPDATE email_outbox SET approved_at=NULL WHERE id=?",
                           (self.eid,))
            self.assertTrue(I.eligible(self.c,revision="natural"))

    def test_rollback_restores_old_hash_and_review(self):
        I.reconcile(self.c)
        self.c.commit()
        self.c.execute("BEGIN IMMEDIATE")
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.eid,)).fetchone())
        I.audit_and_replace(self.c,old,self.fresh(),validation=[])
        self.c.rollback()
        now=self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                           (self.eid,)).fetchone()
        self.assertEqual(now["content_hash"],self.old_hash)
        self.assertEqual(now["body_text"],"We offer UV-9999.")
        self.assertFalse(self.c.execute("""SELECT 1 FROM change_log
             WHERE field='owner_requested_ai_inplace_review_rewrite'"""
             ).fetchone())

    def test_stale_approved_or_sent_rows_never_overwrite(self):
        for fld in ("approved_at","sent_at","smtp_message_id"):
            with self.subTest(fld=fld):
                self.c.execute(f"UPDATE email_outbox SET {fld}='2026-11-10'"
                               " WHERE id=?",(self.eid,))
                self.assertFalse(I.eligible(self.c))
                self.c.execute(f"UPDATE email_outbox SET {fld}=NULL "
                               "WHERE id=?",(self.eid,))
        self.assertTrue(I.eligible(self.c))

    def test_validation_failure_leaves_original(self):
        I.reconcile(self.c)
        self.c.commit()
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.eid,)).fetchone())
        with self.assertRaises(RuntimeError):
            I.audit_and_replace(self.c,old,self.fresh(),
                                validation=["bad_signature"])
        self.assertEqual(self.c.execute("SELECT content_hash FROM email_outbox "
                                        "WHERE id=?",(self.eid,)).fetchone()[0],
                         self.old_hash)

    def test_quota_exhausted_worker_defers_then_one_safe_recovery(self):
        import datetime as dt
        import tempfile
        from pathlib import Path
        import email_ai_provider as PROVIDER
        import provider_efficiency_guard as BUDGET
        import provider_result_receipt as RECEIPTS

        I.reconcile(self.c)
        self.c.commit()
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.eid,)).fetchone())
        self.c.execute("BEGIN IMMEDIATE")
        previous=I.audit_and_replace(self.c,old,self.fresh(),validation=[])
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='awaiting_approval' "
                       "WHERE customer_id=?",(self.cid,))
        self.c.commit()
        # Mock the actual 0412 chronology: source saved before the
        # Provider's 09:57 failed new generation.
        self.c.execute("UPDATE email_outbox SET updated_at=? WHERE id=?",
                       ("2026-11-11 09:13:46",self.eid))
        self.c.commit()
        with patch.object(I,"NATURAL_SOURCE_HASH",previous):
            self.assertTrue(I.reconcile(self.c,revision="natural")["claimed"])
            self.c.execute("""UPDATE crm_intake_trial_jobs SET
                stage='needs_human',last_error='copy_generation:provider_error'
                WHERE customer_id=?""",(self.cid,))
            # The lightweight in-memory fixture predates the provider
            # receipt/audit migrations; update ONLY this synthetic DB.
            for column in ("receipt_source","receipt_id"):
                self.c.execute(
                    "ALTER TABLE provider_call_audit ADD COLUMN "+
                    column+" TEXT")
            self.c.execute("""INSERT INTO provider_call_audit
                (id,task_name,prompt_version,provider_mode,model,status,
                 customer_id,skill_routing_version,started_at,finished_at,
                 receipt_source,receipt_id)
                 VALUES('PCA-SYNTH','generate_initial_outreach_v1',?,
                 'codex','synthetic','failed',?,'synthetic',
                 '2026-11-11 09:57:48','2026-11-11 09:57:57',
                 'new_codex_execution',?)""",
                 (PROVIDER.INITIAL_OUTREACH_PROMPT_VERSION,self.cid,"a"*20))
            self.c.commit()
            with tempfile.TemporaryDirectory() as td:
                root=Path(td)
                receipt=root/"provider_receipts"/("a"*64)
                receipt.mkdir(parents=True)
                message="You've hit your usage limit. Try again at 10:46 AM."
                (receipt/"tool_events.jsonl").write_text("\n".join([
                    json.dumps({"type":"thread.started"}),
                    json.dumps({"type":"error","message":message}),
                    json.dumps({"type":"turn.failed","error":{"message":message}})]))
                early=dt.datetime(2026,11,11,10,0,tzinfo=BUDGET.SHANGHAI)
                later=dt.datetime(2026,11,11,10,50,tzinfo=BUDGET.SHANGHAI)
                with patch.object(PROVIDER,"RUNTIME_SETTINGS_PATH",root/"settings.json"),\
                     patch.object(BUDGET,"trip",return_value=True) as trip:
                    check=I.recover_verified_quota_refusal(
                        self.c,now=early,dry_run=True)
                    self.assertEqual(check["next_attempt_at"],"2026-11-11 10:49:00")
                    self.assertEqual(
                        I.recover_verified_quota_refusal(self.c,now=early)["status"],
                        "verified_quota_cooldown")
                    trip.assert_called_once()
                    self.assertEqual(self.c.execute(
                        "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                        (self.cid,)).fetchone()[0],"quota_cooldown")
                    with patch.object(RECEIPTS,"inspect",return_value={
                            "can_confirm":True,"candidate_output":False}),\
                         patch.object(RECEIPTS,"archive_for_confirmed_retry") as archive:
                        outcome=I.recover_verified_quota_refusal(self.c,now=later)
                        self.assertEqual(outcome["status"],"queued_once")
                        archive.assert_called_once()
                row=dict(self.c.execute(
                    "SELECT * FROM email_outbox WHERE id=?",(self.eid,)
                ).fetchone())
                self.assertEqual(row["status"],"awaiting_approval")
                self.assertIsNone(row["approved_at"])
                self.assertIsNone(row["sent_at"])
                self.assertEqual(row["content_hash"],previous)
                self.assertEqual(self.c.execute(
                    "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                    (self.cid,)).fetchone()[0],I.NATURAL_STAGE)
                self.assertTrue(I.eligible(
                    self.c,claimed=True,revision="natural"))
                self.assertEqual(I.recover_verified_quota_refusal(
                    self.c,now=later)["status"],"not_applicable")


    def test_completed_family_receipt_is_requeued_once_without_new_model_call(self):
        import email_ai_provider as PROVIDER
        import provider_efficiency_guard as GUARD
        import first_touch_grade_confidence as GRADE
        self.assertTrue(I.reconcile(self.c)["claimed"])
        self.c.commit()
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.eid,)).fetchone())
        replacement=self.fresh()
        md=json.loads(replacement["ai_metadata_json"])
        md["grounded_copy_evidence"]["grade_decisions"]=[
            {"code":"UV-P","family":"uv_absorber",
             "source_url":"https://fictional.com/products"}]
        replacement["ai_metadata_json"]=json.dumps(md)
        self.c.execute("BEGIN IMMEDIATE")
        source_hash=I.audit_and_replace(self.c,old,replacement,validation=[])
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='awaiting_approval' "
                       "WHERE customer_id=?",(self.cid,))
        self.c.commit()
        self.c.execute("UPDATE email_outbox SET updated_at=? WHERE id=?",
                       ("2026-11-11 09:13:46",self.eid))
        self.c.commit()
        for column in ("receipt_source","receipt_id"):
            self.c.execute("ALTER TABLE provider_call_audit ADD COLUMN "+
                           column+" TEXT")
        self.c.execute("""INSERT INTO provider_call_audit
            (id,task_name,prompt_version,provider_mode,model,status,
             customer_id,skill_routing_version,started_at,finished_at,
             receipt_source,receipt_id)
             VALUES('PCA-FAMILY','generate_initial_outreach_v1',?,
             'codex','synthetic','completed',?,'synthetic',
             '2026-11-11 10:50:42','2026-11-11 10:51:26',
             'new_codex_execution',?)""",
             (PROVIDER.INITIAL_OUTREACH_PROMPT_VERSION,self.cid,"a"*20))
        self.c.commit()
        GUARD.mark(self.c,self.cid,"synthetic-evidence",
                   "provider_copy_rejected",reason="unapproved_focus_grade",
                   task_name="generate_initial_outreach_v1:central_copy_gate")
        result={
            "focus_products":["紫外线吸收剂"],
            "suggested_subject":"UV absorber supply — purchasing contact",
            "suggested_body":("Our company supplies UV absorber families. "
                "Would you forward this email to raw-material purchasing?"),
            "risk_flags":[],
            "_provider_audit":{"research_activity":{"web_calls":1,
                                                     "local_commands":0}}}
        with patch.object(I,"NATURAL_SOURCE_HASH",source_hash), \
             patch.object(PROVIDER,"load_completed_initial_outreach_receipt",
                          return_value=result) as load, \
             patch.object(GRADE,"evaluate",
                          return_value=[{"family":"uv_absorber","allowed":False}]):
            self.assertTrue(I.reconcile(self.c,revision="natural")["claimed"])
            self.c.execute("""UPDATE crm_intake_trial_jobs SET
                stage='needs_human',last_error=?
                WHERE customer_id=?""",(I.FOCUS_REPLAY_REASON,self.cid))
            self.c.commit()
            self.assertEqual(I.recover_rejected_focus_family(
                self.c,dry_run=True)["status"],"verified_family_replay_ready")
            recovery=I.recover_rejected_focus_family(self.c)
            self.assertEqual(recovery["status"],"queued_verified_prior_receipt")
            self.assertEqual(recovery["receipt"],"a"*20)
            self.assertEqual(I.replay_receipt_for_claimed_job(self.c,self.cid),
                             "a"*20)
            self.assertEqual(I.recover_rejected_focus_family(
                self.c)["status"],"not_applicable")
            self.assertTrue(load.called)
            current=dict(self.c.execute(
                "SELECT * FROM email_outbox WHERE id=?",(self.eid,)
            ).fetchone())
            self.assertEqual(current["content_hash"],source_hash)
            self.assertIsNone(current["approved_at"])
            self.assertIsNone(current["sent_at"])
            self.assertEqual(current["status"],"awaiting_approval")
            self.c.execute("UPDATE email_outbox SET sent_at='2026-11-11' "
                           "WHERE id=?",(self.eid,))
            self.assertFalse(I.validated_replay_receipt(self.c,"a"*20))

    def test_background_worker_overwrites_same_review_id(self):
        import tempfile
        from pathlib import Path
        import lanjing_intake_trial_service as TRIAL
        import lanjing_initial_outreach_service as FIRST
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"worker.sqlite3")
            with db.get_conn(path) as dst:self.c.backup(dst)
            history={"restrictions":[],"historical_only":{},"contacts":[],"evidence":[]}
            def fake_canonical(conn,customer,contact,tid,candidate,state,draft,**kw):
                self.assertEqual(kw.get("reuse_review_id"),self.eid)
                self.assertEqual(tid,self.tid)
                old=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                      (self.eid,)).fetchone())
                self.assertEqual(old["status"],"awaiting_approval")
                copy=self.fresh()
                copy["subject"]=draft["subject"]
                copy["body_text"]=draft["body"]
                copy["ai_metadata_json"]=json.dumps({
                    "trial_inquiry_only":True,"inplace_quality_source":self.eid,
                    "grounded_copy_evidence":{"seller_offer_candidates":[],
                       "official_application_terms":["PVC"],
                       "evidence_confidence_policy":
                           "first_touch_grade_evidence_confidence_v2"}})
                I.audit_and_replace(conn,old,copy,validation=[])
                return {"created":True,"replaced_in_place":True,
                        "outbox_id":self.eid}
            with (
                patch.object(TRIAL,"get_conn",lambda:db.get_conn(path)),
                patch("company_runtime_scope.active_company",return_value="LANJING"),
                patch.object(TRIAL.PROGRESS,"project",return_value={
                    "stages":[{"done":True}]*3}),
                patch.object(FIRST,"_facts",return_value=({},history)),
                patch.object(FIRST,"_restriction_errors",return_value=[]),
                patch("lanjing_historical_referral_intelligence."
                      "relationship_first_touch_block",return_value=False),
                patch.object(TRIAL.REFERRAL,"provider_history_pack",
                    return_value={"explicit_customer_referral":{"known":False}}),
                patch.object(TRIAL.AIP,"provider_status",
                    return_value={"callable":True,"mode":"codex",
                                  "effective_model":"synthetic"}),
                patch.object(TRIAL.COPY,"_ai_first_touch_copy",
                    return_value=(
                        "UV absorber supply for PVC conduit applications",
                        "Our UV absorber families can be evaluated for "
                        "PVC conduit and fitting applications where "
                        "outdoor durability is relevant. Could you forward "
                        "this to raw-material purchasing?", "ai_provider")),
                patch.object(TRIAL.AWS,"_create_email_draft",
                             side_effect=fake_canonical),
                patch.object(TRIAL.FIRST,"approval_errors",return_value=[]),
                patch.object(TRIAL.EOS,"outbound_closing_errors",
                             return_value=[]),
                patch.object(TRIAL.EOS,"mandatory_ai_source_errors",
                             return_value=[]),
            ):
                result=TRIAL.run_once()
            self.assertEqual(result["action"],"draft_waiting_approval",result)
            self.assertEqual(result["outbox_id"],self.eid)
            with db.get_conn(path) as conn:
                new=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                      (self.eid,)).fetchone())
                job=conn.execute("SELECT stage,outbox_id FROM "
                    "crm_intake_trial_jobs WHERE customer_id=?",(self.cid,)).fetchone()
                self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox"
                                              ).fetchone()[0],1)
                self.assertEqual(conn.execute("SELECT count(*) FROM tasks"
                                              ).fetchone()[0],1)
                self.assertEqual(tuple(job),("awaiting_approval",self.eid))
                self.assertEqual(new["status"],"awaiting_approval")
                self.assertIsNone(new["approved_at"])
                self.assertIsNone(new["sent_at"])
                self.assertNotEqual(new["content_hash"],self.old_hash)
                self.assertEqual(EOS.compute_content_hash(new),new["content_hash"])

if __name__=="__main__":
    unittest.main()
